from __future__ import annotations

"""Live, real-vehicle sequencing for the Yard Management Flask application.

Current truth comes only from the two published Google Sheet CSV feeds:
* Source A: Gate Entry / vehicle journey rows (vehicle_excel_source.py)
* Source B: SAP/material inventory rows (this module)

SQLite (the application's existing SQLAlchemy engine) is used only for durable
journey history, idempotent status transitions, recommendations, alerts,
acknowledgements and TAT analytics.
"""

import copy
import csv
import hashlib
import io
import json
import logging
import os
import re
import smtplib
import threading
import time
import urllib.request
from collections import defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from email.message import EmailMessage
from itertools import combinations
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from flask import jsonify, request, session
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

import vehicle_excel_source as gate_source
import yard_google_sheets
from material_business_rules import (
    detect_special_category,
    is_excluded_for_vehicle_loading,
    normalize_key as normalize_business_key,
    normalize_text,
    special_label,
)

try:
    import requests  # type: ignore
except Exception:  # pragma: no cover
    requests = None  # type: ignore

# Read-only Dispatch Created-DO link (Vehicle Sequencing only; never imports Dispatch).
try:
    import vehicle_dispatch_link as dolink
except Exception as _dolink_exc:  # pragma: no cover - integration degrades, sequencing keeps working
    dolink = None  # type: ignore
    logging.getLogger(__name__).warning("Created DO link helper unavailable: %s", _dolink_exc)

LOG = logging.getLogger(__name__)
VEH_SEQ_VERSION = "2026-12-02.real-vehicles.v14-created-do-link"
IST_TZ = timezone(timedelta(hours=5, minutes=30))

MATERIAL_SHEET_CSV_URL = os.getenv(
    "VEHICLE_MATERIAL_CSV_URL",
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl/pub?output=csv",
)
MATERIAL_CACHE_TTL_SECONDS = max(5, int(os.getenv("VEHICLE_MATERIAL_CACHE_SECONDS", "45")))
MATERIAL_STALE_AFTER_SECONDS = max(
    MATERIAL_CACHE_TTL_SECONDS,
    int(os.getenv("VEHICLE_MATERIAL_STALE_AFTER_SECONDS", "120")),
)
MATERIAL_FETCH_TIMEOUT_SECONDS = max(3, int(os.getenv("VEHICLE_MATERIAL_FETCH_TIMEOUT_SECONDS", "25")))

# How long an unforced build_snapshot() result may be reused as-is for another
# unforced call that arrives almost immediately after (result-coalescing —
# see VehicleSequencingService._last_snapshot). Small on purpose: this is
# only meant to collapse a burst of near-simultaneous requests, not to make
# the live board feel stale. An explicit force=True always bypasses this.
VEHICLE_SNAPSHOT_COALESCE_SECONDS = max(0.0, float(os.getenv("VEHICLE_SNAPSHOT_COALESCE_SECONDS", "2.0")))

WEIGHT_TOLERANCE_TONS = max(0.0, float(os.getenv("VEHICLE_WEIGHT_TOLERANCE_TONS", "0.10")))
PGI_REMINDER_MINUTES = max(1, int(os.getenv("VEHICLE_PGI_REMINDER_MINUTES", "10")))
PGI_ESCALATION_MINUTES = max(PGI_REMINDER_MINUTES, int(os.getenv("VEHICLE_PGI_ESCALATION_MINUTES", "20")))
PGI_CRITICAL_MINUTES = max(PGI_ESCALATION_MINUTES, int(os.getenv("VEHICLE_PGI_CRITICAL_MINUTES", "30")))
T_WAIT_ESCALATION_MINUTES = max(1, int(os.getenv("VEHICLE_T_WAIT_ESCALATION_MINUTES", "30")))

SOURCE_STATUSES = {"I", "T", "W", "G", "O"}
STATUS_RANK = {"I": 1, "T": 2, "W": 3, "G": 4, "O": 5}
STATUS_LABELS = {
    "I": "Entered Plant",
    "T": "Ready for Loading",
    "W": "Loading Done - Do PGI",
    "G": "Billing Done - Send to Gate",
    "O": "Gate Out - Done",
}


def _status_label(status: Any) -> str:
    """Human-readable journey stage for UI/email text; raw codes remain internal."""
    code = _clean_code(status)[:1]
    return STATUS_LABELS.get(code, "Journey Stage Needs Review" if code else "Stage Not Available")

# Loading points are VEHICLE destinations.  FG plates do not have to sit on
# an LP anchor bin: normal crane rehandling is part of the loading process.  Each
# storage area therefore belongs to an operational LP SERVICE TERRITORY.
#
# Business territories confirmed for this workflow:
#   EF34-44  -> LP1     EF45-54 -> LP2     EF55-67 -> LP3
#   DE34-65  -> LP4     DE66-67 -> LP7
#   AC34-67  -> LP9
#   all CTLDE bins -> LP11      all CTLCD bins -> LP12
#
# Row/suffix letters (A/B/C/D/E/F/G...) do not alter the territory.  Anchor bins
# remain display/reference metadata only; they do NOT define loadable material.
LOADING_POINTS: List[Dict[str, Any]] = [
    {"id": "LP1", "name": "Loading Point 1", "anchor_bins": ["EF37C", "EF37D"], "family": "EF34-44", "service_zone": "EF34-44 (all rows/suffixes)"},
    {"id": "LP2", "name": "Loading Point 2", "anchor_bins": ["EF49C", "EF49D", "EF50C", "EF50D"], "family": "EF45-54", "service_zone": "EF45-54 (all rows/suffixes)"},
    {"id": "LP3", "name": "Loading Point 3", "anchor_bins": ["EF61C", "EF61D"], "family": "EF55-67", "service_zone": "EF55-67 (all rows/suffixes)"},
    {"id": "LP4", "name": "Loading Point 4", "anchor_bins": ["DE36C", "DE36D"], "family": "DE34-65", "service_zone": "DE34-65 (all rows/suffixes)"},
    {"id": "LP7", "name": "Loading Point 7", "anchor_bins": ["DE66D", "DE67D"], "family": "DE66-67", "service_zone": "DE66-67 (all rows/suffixes)"},
    {"id": "LP9", "name": "Loading Point 9", "anchor_bins": ["AC66E", "AC66F", "AC67E", "AC67F"], "family": "AC34-67", "service_zone": "AC34-67 (all rows/suffixes)"},
    {
        "id": "LP11",
        "name": "Loading Point 11 - CTLDE",
        "anchor_bins": [
            "CTLDE14A", "CTLDE14B", "CTLDE14C", "CTLDE15B", "CTLDE15C",
            "CTLDE16B", "CTLDE16C", "CTLDE16D", "CTLDE17B", "CTLDE17C",
            "CTLDE17D", "CTLDE17E",
        ],
        "family": "CTLDE",
        "service_zone": "All CTLDE bins",
    },
    {
        "id": "LP12",
        "name": "Loading Point 12 - CTLCD",
        "anchor_bins": [
            "CTLCD14A", "CTLCD14B", "CTLCD14C", "CTLCD15B", "CTLCD15C",
            "CTLCD16B", "CTLCD16C", "CTLCD16D", "CTLCD17B", "CTLCD17C",
            "CTLCD17D", "CTLCD17E",
        ],
        "family": "CTLCD",
        "service_zone": "All CTLCD bins",
    },
]
LP_BY_ID = {lp["id"]: lp for lp in LOADING_POINTS}

# Truck movement is planned BAY-FIRST. Multiple loading points inside one bay do
# not mean multiple truck stops. The truck uses one chosen loading point in that bay,
# while selected plates stay in their current bins and are loaded directly by the bay
# cranes. A second truck stop is added only when another bay is genuinely required.
LP_TO_BAY: Dict[str, str] = {
    "LP1": "EF", "LP2": "EF", "LP3": "EF",
    "LP4": "DE", "LP7": "DE",
    "LP9": "AC", "LP11": "CTLDE", "LP12": "CTLCD",
}
BAY_LOADING_POINTS: Dict[str, List[str]] = {
    "EF": ["LP1", "LP2", "LP3"],
    "DE": ["LP4", "LP7"],
    "AC": ["LP9"],
    "CTLDE": ["LP11"],
    "CTLCD": ["LP12"],
}
# Central/default destination is used only when a bay is known but current plate
# locations do not distinguish between that bay's loading points.
BAY_DEFAULT_LP: Dict[str, str] = {
    "EF": "LP2", "DE": "LP4", "AC": "LP9", "CTLDE": "LP11", "CTLCD": "LP12",
}
BAY_ORDER = ["EF", "DE", "AC", "CTLDE", "CTLCD"]
DEFAULT_FALLBACK_LP = re.sub(r"[^A-Z0-9]+", "", str(os.getenv("VEHICLE_DEFAULT_LOADING_POINT", "LP2") or "LP2").upper()) or "LP2"
if DEFAULT_FALLBACK_LP not in LP_BY_ID:
    DEFAULT_FALLBACK_LP = "LP2"


# -----------------------------------------------------------------------------
# Generic helpers
# -----------------------------------------------------------------------------

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_ist() -> datetime:
    return datetime.now(IST_TZ)


def _iso_utc(dt: Optional[datetime] = None) -> str:
    return (dt or _now_utc()).replace(microsecond=0).isoformat()


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(microsecond=0).isoformat() if dt else None


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _clean(value: Any) -> str:
    return normalize_text(value)


def _clean_code(value: Any) -> str:
    # Bin IDs and business keys arrive with spaces, hyphens and punctuation drift.
    # Canonicalising to alphanumerics makes EF-49C, EF 49C and EF49C equivalent.
    return re.sub(r"[^A-Z0-9]+", "", _clean(value).upper())


def _parse_float(value: Any) -> Optional[float]:
    text_value = _clean(value)
    if not text_value:
        return None
    text_value = text_value.replace(",", "")
    match = re.search(r"-?\d+(?:\.\d+)?", text_value)
    if not match:
        return None
    try:
        return float(match.group(0))
    except Exception:
        return None


def _round_tons(value: Any) -> float:
    try:
        return round(float(value or 0.0), 3)
    except Exception:
        return 0.0


def normalize_so_no(value: Any) -> str:
    """Normalise SO numbers without losing meaningful digits."""
    raw = _clean(value)
    if not raw:
        return ""
    raw = re.sub(r"\.0+$", "", raw)
    if "|" in raw:
        raw = raw.split("|", 1)[0]
    compact = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    if compact.isdigit():
        compact = compact.lstrip("0") or "0"
    return compact


def normalize_so_item(value: Any, so_no: Any = None) -> str:
    """Map 20, 000020 and SO|000020 to the same logical item ``20``."""
    raw = _clean(value)
    if not raw:
        return ""
    raw = re.sub(r"\.0+$", "", raw)
    if "|" in raw:
        raw = raw.rsplit("|", 1)[-1]
    so_norm = normalize_so_no(so_no)
    if so_norm and raw.upper().startswith(so_norm.upper()) and len(raw) > len(so_norm):
        raw = raw[len(so_norm) :].lstrip("|- /_")
    groups = re.findall(r"\d+", raw)
    if groups:
        try:
            return str(int(groups[-1]))
        except Exception:
            return groups[-1].lstrip("0") or "0"
    return re.sub(r"[^A-Za-z0-9]", "", raw).upper()


def normalize_delivery_no(value: Any) -> str:
    raw = _clean(value)
    if not raw:
        return ""
    raw = re.sub(r"\.0+$", "", raw)
    compact = re.sub(r"[^A-Za-z0-9]+", "", raw).upper()
    if compact.isdigit():
        compact = compact.lstrip("0") or "0"
    return compact


def _normalise_so_pair(so_no_raw: Any, so_item_raw: Any) -> Tuple[str, str]:
    """Recover SO/item even when SAP exports them as one composite value.

    Supported examples include ``SO No=6005010744, SO_ITEM=000020`` and exports
    where either column contains ``6005010744|000020``.
    """
    so_text = _clean(so_no_raw)
    item_text = _clean(so_item_raw)
    composite_candidates = [item_text, so_text]
    recovered_so = so_text
    recovered_item = item_text
    for candidate in composite_candidates:
        if "|" not in candidate:
            continue
        left, right = candidate.split("|", 1)
        if not recovered_so or normalize_so_no(recovered_so) in {"", "0"}:
            recovered_so = left
        if not recovered_item or candidate == so_text:
            recovered_item = right
        break
    return normalize_so_no(recovered_so), normalize_so_item(recovered_item, recovered_so)


def _normalise_csv_row(raw_row: Dict[str, Any]) -> Dict[str, str]:
    return {normalize_business_key(k): _clean(v) for k, v in (raw_row or {}).items() if k is not None}


def _get_value(row: Dict[str, Any], *names: str) -> str:
    for name in names:
        key = normalize_business_key(name)
        if key in row:
            return _clean(row.get(key))
    return ""


def _vehicle_material_classification(status_value: Any) -> str:
    """Vehicle Sequencing readiness authority.

    Only the live material sheet ``Status`` column is used here:
      * FG  -> ready material
      * WIP -> not ready
      * anything else -> UNKNOWN / data check

    The application's older Material_Status business mapping is deliberately not
    used by this module. Special-material exclusion remains a separate safety rule.
    """
    value = _clean(status_value).strip().upper()
    if value == "FG":
        return "FG"
    if value == "WIP":
        return "WIP"
    return "UNKNOWN"


# -----------------------------------------------------------------------------
# Date/time parsing from the Gate Entry source
# -----------------------------------------------------------------------------
_DATE_FORMATS = (
    "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y",
    "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y",
)
_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
    "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M",
    "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M",
    "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M",
    "%d %b %Y %H:%M:%S", "%d %b %Y %H:%M",
)
_TIME_FORMATS = ("%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p")


def _parse_excel_date_serial(raw: str) -> Optional[date]:
    try:
        serial = float(raw)
        if 20000 <= serial <= 80000:
            return (datetime(1899, 12, 30) + timedelta(days=serial)).date()
    except Exception:
        pass
    return None


def _parse_date_part(value: Any) -> Optional[date]:
    raw = _clean(value)
    if not raw:
        return None
    serial_date = _parse_excel_date_serial(raw)
    if serial_date:
        return serial_date
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.date()
    except Exception:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except Exception:
            continue
    return None


def _parse_time_part(value: Any) -> Optional[dt_time]:
    raw = _clean(value)
    if not raw:
        return dt_time(0, 0)
    try:
        numeric = float(raw)
        if 0 <= numeric < 1:
            seconds = int(round(numeric * 86400)) % 86400
            return dt_time(seconds // 3600, (seconds % 3600) // 60, seconds % 60)
    except Exception:
        pass
    raw2 = raw.upper().replace(".", "")
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(raw2, fmt).time()
        except Exception:
            continue
    try:
        return dt_time.fromisoformat(raw)
    except Exception:
        return None


def parse_source_datetime(date_value: Any, time_value: Any = None) -> Optional[datetime]:
    date_raw = _clean(date_value)
    time_raw = _clean(time_value)

    # Some feeds put the complete timestamp in the date column.
    if date_raw:
        iso_candidate = date_raw.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST_TZ)
            return dt.astimezone(IST_TZ)
        except Exception:
            pass
        joined = f"{date_raw} {time_raw}".strip()
        for fmt in _DATETIME_FORMATS:
            try:
                return datetime.strptime(joined, fmt).replace(tzinfo=IST_TZ)
            except Exception:
                continue

    d = _parse_date_part(date_value)
    if d is None:
        return None
    t = _parse_time_part(time_value)
    if t is None:
        t = dt_time(0, 0)
    return datetime.combine(d, t, tzinfo=IST_TZ)


def _elapsed_minutes(start_iso: Optional[str], now: Optional[datetime] = None) -> Optional[float]:
    if not start_iso:
        return None
    try:
        dt = datetime.fromisoformat(start_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST_TZ)
        return round(max(0.0, ((now or _now_ist()) - dt.astimezone(IST_TZ)).total_seconds() / 60.0), 1)
    except Exception:
        return None


def _minutes_between(start_iso: Optional[str], end_iso: Optional[str]) -> Optional[float]:
    if not start_iso or not end_iso:
        return None
    try:
        a = datetime.fromisoformat(start_iso)
        b = datetime.fromisoformat(end_iso)
        if a.tzinfo is None:
            a = a.replace(tzinfo=IST_TZ)
        if b.tzinfo is None:
            b = b.replace(tzinfo=IST_TZ)
        return round(max(0.0, (b - a).total_seconds() / 60.0), 1)
    except Exception:
        return None


# -----------------------------------------------------------------------------
# Live SAP/material source (Source B)
# -----------------------------------------------------------------------------
_material_cache_lock = threading.Lock()
_material_cache: Dict[str, Any] = {
    "rows": [],
    "lookup": {},
    "delivery_lookup": {},
    "last_attempt_at": None,
    "last_success_at": None,
    "last_error": None,
    "last_good_monotonic": 0.0,
    "debug": {},
}


def _download_csv_text(url: str, timeout: int) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 YardManagementVehicleSequencing/2.1",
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


def _material_row_from_csv(raw: Dict[str, Any], index: int) -> Optional[Dict[str, Any]]:
    row = _normalise_csv_row(raw)
    if not row or not any(_clean(v) for v in row.values()):
        return None

    so_no_raw = _get_value(row, "SO No", "SO_No", "SONo", "SO Number", "Sales Order", "Sales Order No")
    so_item_raw = _get_value(row, "SO_ITEM", "SO Item", "SOITEM", "Sales Order Item", "Item No")
    delivery_raw = _get_value(
        row,
        "Delivery No", "Delivery Number", "Delivery", "DeliveryNo", "Delivery No.",
        "Deliv No", "Deliv. No.", "Outbound Delivery", "Outbound Delivery No",
        "Delivery Document", "Delivery Doc", "Delivery Doc No",
    )
    status = _get_value(row, "Status")
    material_status = _get_value(row, "Material_Status", "Material Status")
    pk_mat_batch = _get_value(row, "PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH")
    material_number = _get_value(row, "Material Number", "Material_Number", "Material No", "Material")
    batch = _get_value(row, "Batch", "Batch No", "BATCH")
    batch_storage_bin = _get_value(row, "Batch Storage Bin", "Batch_Storage_Bin", "Storage Bin", "Bin")
    slocation = _get_value(row, "SLocation", "S Location", "Storage Location")
    qty = _parse_float(_get_value(row, "Qty", "Qty(Wt)", "Qty Wt", "Quantity", "Weight", "V_WEIGHT")) or 0.0
    fi_rel_text = _get_value(row, "FI_Rel_text", "FI Rel Text", "FI Release")
    mvt = _get_value(row, "MVT", "Movement Type")

    so_no, so_item = _normalise_so_pair(so_no_raw, so_item_raw)
    delivery_no = normalize_delivery_no(delivery_raw)
    category = _vehicle_material_classification(status)
    special = detect_special_category(pk_mat_batch, material_number)

    return {
        "source_row_no": index + 2,
        "so_no_raw": so_no_raw,
        "so_item_raw": so_item_raw,
        "delivery_no_raw": delivery_raw,
        "delivery_no": delivery_no,
        "so_no": so_no,
        "so_item": so_item,
        "batch": batch,
        "pk_mat_batch": pk_mat_batch,
        "material_number": material_number,
        "qty": round(max(0.0, qty), 6),
        "batch_storage_bin": _clean_code(batch_storage_bin),
        "fi_rel_text": fi_rel_text,
        "status": status,
        "material_status": material_status,
        "classification": category,
        "special_category": special,
        "slocation": _clean_code(slocation),
        "mvt": mvt,
    }


def _fetch_and_index_materials(force: bool = False) -> Tuple[
    List[Dict[str, Any]],
    Dict[Tuple[str, str], List[Dict[str, Any]]],
    Dict[str, List[Dict[str, Any]]],
    Dict[str, Any],
]:
    # SAP/material side of this module reads the SAME primary Yard/SAP sheet
    # as the rest of the app — reuse the shared single-flight cache instead
    # of downloading it independently. (Gate Entry, Source A, is a genuinely
    # different sheet and stays independent in vehicle_excel_source.py.)
    # `force` is only True for an explicit operator "force refresh" action,
    # matching the shared cache's force_refresh contract.
    if force:
        yard_google_sheets.request_background_sheet_refresh()
    reader = yard_google_sheets.fetch_sheet_rows()
    rows: List[Dict[str, Any]] = []
    lookup: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    delivery_lookup: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    received = 0
    skipped = 0
    rows_with_so_item = 0
    rows_with_delivery = 0

    for index, raw in enumerate(reader):
        received += 1
        item = _material_row_from_csv(raw, index)
        if item is None:
            skipped += 1
            continue
        rows.append(item)
        if item["so_no"] and item["so_item"]:
            lookup[(item["so_no"], item["so_item"])].append(item)
            rows_with_so_item += 1
        if item["delivery_no"]:
            delivery_lookup[item["delivery_no"]].append(item)
            rows_with_delivery += 1

    debug = {
        "material_rows_received": received,
        "material_rows_valid": len(rows),
        "material_rows_skipped": skipped,
        "material_rows_with_so_item": rows_with_so_item,
        "material_rows_with_delivery": rows_with_delivery,
        "material_lookup_keys": len(lookup),
        "material_delivery_lookup_keys": len(delivery_lookup),
        "material_headers": list(rows[0].keys()) if rows else [],
    }
    return rows, dict(lookup), dict(delivery_lookup), debug


def fetch_material_snapshot(force: bool = False) -> Dict[str, Any]:
    """Return the current SAP/material snapshot without nesting cache locks."""
    now_mono = time.monotonic()
    with _material_cache_lock:
        age = now_mono - float(_material_cache.get("last_good_monotonic") or 0.0)
        use_cached_snapshot = bool(
            not force
            and _material_cache.get("rows")
            and age < MATERIAL_CACHE_TTL_SECONDS
        )

    if use_cached_snapshot:
        return _material_snapshot_from_cache(fetch_attempted=False, fetch_ok=True)

    attempt_at = _iso_utc()
    try:
        rows, lookup, delivery_lookup, debug = _fetch_and_index_materials(force=force)
        if not rows:
            raise ValueError("SAP/material CSV returned zero usable rows")
        with _material_cache_lock:
            _material_cache.update(
                rows=rows,
                lookup=lookup,
                delivery_lookup=delivery_lookup,
                last_attempt_at=attempt_at,
                last_success_at=_iso_utc(),
                last_error=None,
                last_good_monotonic=time.monotonic(),
                debug=debug,
            )
        return _material_snapshot_from_cache(fetch_attempted=True, fetch_ok=True)
    except Exception as exc:
        with _material_cache_lock:
            _material_cache["last_attempt_at"] = attempt_at
            _material_cache["last_error"] = str(exc)
            has_cache = bool(_material_cache.get("rows"))
        LOG.warning("Vehicle Sequencing material feed refresh failed: %s", exc)
        return _material_snapshot_from_cache(fetch_attempted=True, fetch_ok=False, no_cache=not has_cache)


def _material_snapshot_from_cache(fetch_attempted: bool, fetch_ok: bool, no_cache: bool = False) -> Dict[str, Any]:
    with _material_cache_lock:
        rows = [dict(r) for r in (_material_cache.get("rows") or [])]
        lookup = {k: [dict(x) for x in v] for k, v in (_material_cache.get("lookup") or {}).items()}
        delivery_lookup = {k: [dict(x) for x in v] for k, v in (_material_cache.get("delivery_lookup") or {}).items()}
        last_success_at = _material_cache.get("last_success_at")
        last_attempt_at = _material_cache.get("last_attempt_at")
        last_error = _material_cache.get("last_error")
        debug = dict(_material_cache.get("debug") or {})
        age = max(0.0, time.monotonic() - float(_material_cache.get("last_good_monotonic") or 0.0)) if last_success_at else None

    if no_cache:
        state = "ERROR"
    elif not fetch_ok:
        state = "USING_LAST_VALID_SNAPSHOT"
    elif age is not None and age > MATERIAL_STALE_AFTER_SECONDS:
        state = "STALE_DATA"
    else:
        state = "LIVE"
    return {
        "rows": rows,
        "lookup": lookup,
        "delivery_lookup": delivery_lookup,
        "ok": bool(rows) and not no_cache,
        "fetch_ok": fetch_ok,
        "fetch_attempted": fetch_attempted,
        "using_cached_snapshot": bool(rows) and not fetch_ok,
        "state": state,
        "last_attempt_at": last_attempt_at,
        "last_success_at": last_success_at,
        "cache_age_seconds": round(age, 1) if age is not None else None,
        "error": last_error,
        "debug": debug,
        "source_name": "Live SAP / Material Inventory",
        "source_url": MATERIAL_SHEET_CSV_URL,
    }


# -----------------------------------------------------------------------------
# Yard/loading-point mapping
# -----------------------------------------------------------------------------

def _normalise_layout_map(layout_rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for raw in layout_rows or []:
        if not isinstance(raw, dict):
            continue
        bin_id = _clean_code(raw.get("bin") or raw.get("id"))
        if not bin_id:
            continue
        item = dict(raw)
        x = raw.get("cx")
        y = raw.get("cy")
        if x is None and raw.get("x_pos") is not None:
            try:
                x = float(raw.get("x_pos")) + float(raw.get("width") or 0) / 2.0
            except Exception:
                x = raw.get("x_pos")
        if y is None and raw.get("y_pos") is not None:
            try:
                y = float(raw.get("y_pos")) + float(raw.get("height") or 0) / 2.0
            except Exception:
                y = raw.get("y_pos")
        item["cx"], item["cy"] = x, y
        out[bin_id] = item
    return out


def map_bin_to_loading_point(batch_storage_bin: Any) -> Optional[str]:
    """Return the CONFIRMED business territory for a storage-bin code.

    This function intentionally contains only the operating rules confirmed by the
    yard team.  It is the first routing layer and therefore overrides geometry.
    For example EF44 always belongs to LP1 even when a straight-line calculation
    would put an EF44 cell closer to another loading point.

    ``resolve_bin_loading_point`` adds the second layer for every other legitimate
    bin present in the yard layout.
    """
    b = _clean_code(batch_storage_bin)
    if not b:
        return None

    # CTL identifiers sometimes arrive with operational prefixes/suffixes (for
    # example IBCTLCDWIP).  The embedded CTL family is still authoritative.
    if "CTLDE" in b:
        return "LP11"
    if "CTLCD" in b:
        return "LP12"

    match = re.match(r"^(EF|DE|AC)(\d{1,3})", b)
    if not match:
        return None
    prefix, number = match.group(1), int(match.group(2))

    if prefix == "EF":
        if 34 <= number <= 44:
            return "LP1"
        if 45 <= number <= 54:
            return "LP2"
        if 55 <= number <= 67:
            return "LP3"
    elif prefix == "DE":
        if 34 <= number <= 65:
            return "LP4"
        if 66 <= number <= 67:
            return "LP7"
    elif prefix == "AC":
        # The complete AC operating area is served from LP9.
        if 34 <= number <= 67:
            return "LP9"
    return None


def _layout_xy(item: Optional[Dict[str, Any]]) -> Optional[Tuple[float, float]]:
    if not item:
        return None
    try:
        x = float(item.get("cx"))
        y = float(item.get("cy"))
        return x, y
    except Exception:
        return None


def _bin_family_number(bin_code: Any) -> Tuple[str, Optional[int]]:
    code = _clean_code(bin_code)
    match = re.match(r"^([A-Z]+?)(\d{1,3})", code)
    if not match:
        return "", None
    try:
        return match.group(1), int(match.group(2))
    except Exception:
        return match.group(1), None


def _nearest_lp_for_xy(
    xy: Optional[Tuple[float, float]],
    lp_reference_points: Dict[str, Tuple[float, float]],
) -> Tuple[Optional[str], Optional[float]]:
    if xy is None or not lp_reference_points:
        return None, None
    x, y = xy
    best_lp: Optional[str] = None
    best_distance: Optional[float] = None
    for lp_id, point in lp_reference_points.items():
        try:
            px, py = float(point[0]), float(point[1])
            distance = ((x - px) ** 2 + (y - py) ** 2) ** 0.5
        except Exception:
            continue
        if best_distance is None or distance < best_distance:
            best_lp, best_distance = lp_id, distance
    return best_lp, best_distance


def _build_lp_routing_context(
    layout_map: Dict[str, Dict[str, Any]],
    material_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build a complete, non-blocking yard-bin routing index once per snapshot.

    Routing layers:
      1) confirmed business territory (EF/DE/AC/CTL),
      2) exact yard-layout position -> nearest operational LP,
      3) same yard family/number centroid -> nearest operational LP,
      4) storage-location vote when it is clearly dominant.

    FG Status is never downgraded because of location.  This context is only
    used to decide *where the truck should go* and to describe normal rehandling.
    """
    lp_reference_points: Dict[str, Tuple[float, float]] = {}

    # Prefer the configured LP anchors when they exist in the current yard master.
    # Some CTL anchor labels differ between layout revisions; for those LPs fall
    # back to the centroid of their confirmed service territory.
    for lp in LOADING_POINTS:
        points = [
            _layout_xy(layout_map.get(_clean_code(anchor)))
            for anchor in (lp.get("anchor_bins") or [])
        ]
        points = [pt for pt in points if pt is not None]
        if not points:
            points = [
                _layout_xy(item)
                for bin_id, item in layout_map.items()
                if map_bin_to_loading_point(bin_id) == lp["id"]
            ]
            points = [pt for pt in points if pt is not None]
        if points:
            lp_reference_points[lp["id"]] = (
                sum(pt[0] for pt in points) / len(points),
                sum(pt[1] for pt in points) / len(points),
            )

    family_number_points_raw: Dict[Tuple[str, int], List[Tuple[float, float]]] = defaultdict(list)
    family_points_raw: Dict[str, List[Tuple[float, float]]] = defaultdict(list)
    exact_layout_lp: Dict[str, str] = {}
    exact_layout_distance: Dict[str, float] = {}

    for bin_id, item in layout_map.items():
        xy = _layout_xy(item)
        if xy is None:
            continue
        family, number = _bin_family_number(bin_id)
        if family:
            family_points_raw[family].append(xy)
        if family and number is not None:
            family_number_points_raw[(family, number)].append(xy)

        explicit = map_bin_to_loading_point(bin_id)
        if explicit:
            exact_layout_lp[bin_id] = explicit
            exact_layout_distance[bin_id] = 0.0
        else:
            nearest, distance = _nearest_lp_for_xy(xy, lp_reference_points)
            if nearest:
                exact_layout_lp[bin_id] = nearest
                exact_layout_distance[bin_id] = float(distance or 0.0)

    def centroid(points: Sequence[Tuple[float, float]]) -> Tuple[float, float]:
        return (
            sum(pt[0] for pt in points) / max(1, len(points)),
            sum(pt[1] for pt in points) / max(1, len(points)),
        )

    family_number_points = {key: centroid(points) for key, points in family_number_points_raw.items() if points}
    family_points = {key: centroid(points) for key, points in family_points_raw.items() if points}

    # A Storage Location is used only when its already-routable rows show a clear
    # dominant LP.  Ambiguous SLocations are deliberately not used as a hard rule.
    slocation_votes: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for row in material_rows or []:
        bin_id = _clean_code(row.get("batch_storage_bin"))
        sloc = _clean_code(row.get("slocation"))
        if not sloc or not bin_id:
            continue
        lp = map_bin_to_loading_point(bin_id) or exact_layout_lp.get(bin_id)
        if not lp:
            continue
        qty = max(0.001, float(row.get("qty") or 0.0))
        slocation_votes[sloc][lp] += qty

    slocation_lp: Dict[str, str] = {}
    for sloc, votes in slocation_votes.items():
        ranked = sorted(votes.items(), key=lambda item: (-item[1], item[0]))
        total = sum(v for _, v in ranked)
        if not ranked or total <= 0:
            continue
        top_lp, top_weight = ranked[0]
        second_weight = ranked[1][1] if len(ranked) > 1 else 0.0
        # Require clear evidence rather than converting a mixed storage location
        # into an arbitrary yard routing rule.
        if top_weight / total >= 0.70 and top_weight >= max(1.0, second_weight * 1.75):
            slocation_lp[sloc] = top_lp

    return {
        "lp_reference_points": lp_reference_points,
        "exact_layout_lp": exact_layout_lp,
        "exact_layout_distance": exact_layout_distance,
        "family_number_points": family_number_points,
        "family_points": family_points,
        "slocation_lp": slocation_lp,
        "layout_bin_count": len(layout_map),
        "layout_bins_routed": len(exact_layout_lp),
    }


def resolve_bin_loading_point(
    batch_storage_bin: Any,
    layout_map: Dict[str, Dict[str, Any]],
    routing_context: Dict[str, Any],
    slocation: Any = None,
) -> Dict[str, Any]:
    """Resolve a storage location to an operational LP without blocking FG readiness."""
    code = _clean_code(batch_storage_bin)
    sloc = _clean_code(slocation)
    result = {
        "loading_point": None,
        "assignment_method": "DATA_QUALITY_ONLY",
        "is_layout_bin": False,
        "distance": None,
        "data_quality_warning": False,
    }

    if not code:
        result["data_quality_warning"] = True
        return result

    explicit = map_bin_to_loading_point(code)
    if explicit:
        result.update(
            loading_point=explicit,
            assignment_method="SERVICE_TERRITORY",
            is_layout_bin=code in layout_map,
        )
        return result

    exact_lp = (routing_context.get("exact_layout_lp") or {}).get(code)
    if exact_lp:
        result.update(
            loading_point=exact_lp,
            assignment_method="YARD_LAYOUT_NEAREST",
            is_layout_bin=True,
            distance=(routing_context.get("exact_layout_distance") or {}).get(code),
        )
        return result

    # SAP occasionally wraps a real yard family in process text, e.g. IBEFWIP,
    # IBACWIP or IBCDWIP.  Recover the embedded physical family before treating the
    # value as corrupt.  These are routing fallbacks only; the material Status column remains
    # the readiness authority.
    embedded = re.search(r"(BWPG|BWPH|CTLDE|CTLCD|EF|DE|AC|CD)(\d{1,3})?", code)
    if embedded and not re.match(r"^(EF|DE|AC|CD|BWPG|BWPH|CTLDE|CTLCD)", code):
        family = embedded.group(1)
        number_text = embedded.group(2)
        if family == "CTLDE":
            result.update(loading_point="LP11", assignment_method="EMBEDDED_FAMILY_FALLBACK", data_quality_warning=True)
            return result
        if family == "CTLCD":
            result.update(loading_point="LP12", assignment_method="EMBEDDED_FAMILY_FALLBACK", data_quality_warning=True)
            return result
        if family == "AC":
            result.update(loading_point="LP9", assignment_method="EMBEDDED_FAMILY_FALLBACK", data_quality_warning=True)
            return result
        if family == "EF" and not number_text:
            result.update(loading_point="LP2", assignment_method="EMBEDDED_FAMILY_FALLBACK", data_quality_warning=True)
            return result
        if family == "DE" and not number_text:
            result.update(loading_point="LP4", assignment_method="EMBEDDED_FAMILY_FALLBACK", data_quality_warning=True)
            return result
        family_number_point = None
        if number_text:
            family_number_point = (routing_context.get("family_number_points") or {}).get((family, int(number_text)))
        family_point = family_number_point or (routing_context.get("family_points") or {}).get(family)
        if family_point is not None:
            lp, distance = _nearest_lp_for_xy(family_point, routing_context.get("lp_reference_points") or {})
            if lp:
                result.update(
                    loading_point=lp,
                    assignment_method="EMBEDDED_FAMILY_FALLBACK",
                    distance=distance,
                    data_quality_warning=True,
                )
                return result

    family, number = _bin_family_number(code)
    family_number_point = (routing_context.get("family_number_points") or {}).get((family, number)) if family and number is not None else None
    if family_number_point is not None:
        lp, distance = _nearest_lp_for_xy(family_number_point, routing_context.get("lp_reference_points") or {})
        if lp:
            result.update(
                loading_point=lp,
                assignment_method="YARD_LAYOUT_FAMILY_NEAREST",
                distance=distance,
                data_quality_warning=True,
            )
            return result

    # A known yard family without an exact cell still has a useful physical area.
    family_point = (routing_context.get("family_points") or {}).get(family) if family else None
    if family_point is not None:
        lp, distance = _nearest_lp_for_xy(family_point, routing_context.get("lp_reference_points") or {})
        if lp:
            result.update(
                loading_point=lp,
                assignment_method="YARD_LAYOUT_FAMILY_NEAREST",
                distance=distance,
                data_quality_warning=True,
            )
            return result

    sloc_lp = (routing_context.get("slocation_lp") or {}).get(sloc) if sloc else None
    if sloc_lp:
        result.update(
            loading_point=sloc_lp,
            assignment_method="SLOCATION_FALLBACK",
            data_quality_warning=True,
        )
        return result

    # This is not a material-readiness failure.  It means only that the SAP bin
    # value is blank/non-standard and needs a supervisor data-quality correction.
    result["data_quality_warning"] = True
    return result

def optimise_loading_points(
    distribution: Dict[str, float],
    required_qty: float,
    layout_distance: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Choose the operational LP route from FG territory tonnage.

    Rules:
    * A single LP that can complete the truck is preferred.
    * Otherwise the LP with the largest FG share is PRIMARY.
    * Add the minimum number of secondary LPs needed to cover the balance.
    * When several same-cardinality combinations work, choose the one with the
      smallest excess tonnage (e.g. 36 + 5 is preferred over 36 + 18 for a 40 T
      truck).  This avoids unnecessary cross-territory rehandling.
    * Geometric distance is deliberately NOT used to define or override service
      territories.  ``layout_distance`` is accepted only for backward compatibility.
    """
    del layout_distance
    dist = {lp: round(float(w or 0.0), 3) for lp, w in distribution.items() if float(w or 0.0) > 0}
    total = round(sum(dist.values()), 3)
    required = max(0.0, float(required_qty or 0.0))
    if not dist:
        return {
            "primary": None, "secondary": [], "selected": [], "split_required": False,
            "available_total": total, "selected_total": 0.0,
        }

    # Largest material concentration is the natural truck destination.  This is
    # also the provisional route when Del Qty is not yet known.
    ordered = sorted(dist, key=lambda lp: (-dist[lp], lp))
    if required <= WEIGHT_TOLERANCE_TONS:
        primary = ordered[0]
        return {
            "primary": primary, "secondary": [], "selected": [primary],
            "split_required": False, "available_total": total,
            "selected_total": dist[primary],
        }

    individually_sufficient = [lp for lp in ordered if dist[lp] >= required - WEIGHT_TOLERANCE_TONS]
    if individually_sufficient:
        primary = individually_sufficient[0]  # largest sufficient territory
        return {
            "primary": primary,
            "secondary": [],
            "selected": [primary],
            "split_required": False,
            "available_total": total,
            "selected_total": dist[primary],
        }

    primary = ordered[0]
    secondaries = ordered[1:]
    best_combo: Optional[Tuple[str, ...]] = None
    best_key: Optional[Tuple[Any, ...]] = None
    remaining_needed = max(0.0, required - dist[primary])

    # Minimum number of secondary LP visits first.  Within the same number of LPs,
    # use the least extra tonnage beyond the balance needed.
    for count in range(1, len(secondaries) + 1):
        for combo in combinations(secondaries, count):
            weight = sum(dist[x] for x in combo)
            if weight + WEIGHT_TOLERANCE_TONS < remaining_needed:
                continue
            excess = max(0.0, weight - remaining_needed)
            key = (round(excess, 6), round(weight, 6), combo)
            if best_key is None or key < best_key:
                best_key, best_combo = key, combo
        if best_combo is not None:
            break

    if best_combo is None:
        # Total territory FG is insufficient.  Keep the primary concentration plus
        # all remaining territories visible for planning, but readiness stays false.
        best_combo = tuple(secondaries)

    selected = [primary, *best_combo]
    return {
        "primary": primary,
        "secondary": list(best_combo),
        "selected": selected,
        "split_required": len(selected) > 1,
        "available_total": total,
        "selected_total": round(sum(dist[x] for x in selected), 3),
    }



def _loading_bay(loading_point: Any) -> str:
    return LP_TO_BAY.get(_clean_code(loading_point), "")


def _batch_bay(batch: Dict[str, Any]) -> str:
    return _loading_bay(batch.get("loading_point"))



def _pick_batches_weightwise(candidates: Sequence[Dict[str, Any]], needed_qty: float) -> List[Dict[str, Any]]:
    """Pick whole batches with small excess once the source-bin choice is fixed."""
    remaining = max(0.0, float(needed_qty or 0.0))
    pool = [dict(b) for b in candidates if float(b.get("qty") or 0.0) > 0]
    chosen: List[Dict[str, Any]] = []
    while pool and remaining > WEIGHT_TOLERANCE_TONS:
        completing = [b for b in pool if float(b.get("qty") or 0.0) >= remaining - WEIGHT_TOLERANCE_TONS]
        if completing:
            pick = min(
                completing,
                key=lambda b: (float(b.get("qty") or 0.0), str(b.get("batch") or b.get("pk_mat_batch") or "")),
            )
        else:
            pick = max(
                pool,
                key=lambda b: (float(b.get("qty") or 0.0), str(b.get("batch") or b.get("pk_mat_batch") or "")),
            )
        chosen.append(pick)
        remaining = max(0.0, remaining - float(pick.get("qty") or 0.0))
        picked_id = str(pick.get("batch_id") or "")
        if picked_id:
            pool = [b for b in pool if str(b.get("batch_id") or "") != picked_id]
        else:
            pool.remove(pick)
    return chosen


def _pick_batches_to_cover(candidates: Sequence[Dict[str, Any]], needed_qty: float) -> List[Dict[str, Any]]:
    """Pick whole batches while keeping the number of source bins as small as possible.

    Yard rule used here:
      1) if one current bin can complete the requirement, use that bin first;
      2) otherwise use the fewest bins possible by taking the strongest bin groups first;
      3) inside the chosen bin(s), select only enough whole batches to cover the need.

    The bay/LP choice is handled by ``build_bay_first_plate_plan``.  This helper only
    reduces unnecessary plate handling inside the chosen bay.
    """
    remaining = max(0.0, float(needed_qty or 0.0))
    pool = [dict(b) for b in candidates if float(b.get("qty") or 0.0) > 0]
    if not pool or remaining <= WEIGHT_TOLERANCE_TONS:
        return []

    by_bin: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for batch in pool:
        bin_code = _clean_code(batch.get("batch_storage_bin"))
        if not bin_code:
            # A missing/non-standard bin must not merge unrelated plates into one fake bin.
            bin_code = f"NO_BIN::{batch.get('batch_id') or batch.get('batch') or len(by_bin)}"
        by_bin[bin_code].append(batch)

    bin_totals = {
        bin_code: sum(max(0.0, float(b.get("qty") or 0.0)) for b in batches)
        for bin_code, batches in by_bin.items()
    }

    # Best case: complete the need from one physical bin.
    one_bin_options: List[Tuple[Any, ...]] = []
    for bin_code, total in bin_totals.items():
        if total + WEIGHT_TOLERANCE_TONS < remaining:
            continue
        picks = _pick_batches_weightwise(by_bin[bin_code], remaining)
        picked_weight = sum(float(b.get("qty") or 0.0) for b in picks)
        one_bin_options.append((len(picks), max(0.0, picked_weight - remaining), picked_weight, bin_code, picks))
    if one_bin_options:
        one_bin_options.sort(key=lambda item: (item[0], round(item[1], 6), round(item[2], 6), item[3]))
        return [dict(b) for b in one_bin_options[0][4]]

    # No single bin is enough. Taking the largest bin totals first gives the minimum
    # number of source bins required to cross the target.
    ordered_bins = sorted(bin_totals, key=lambda code: (-bin_totals[code], code))
    chosen: List[Dict[str, Any]] = []
    for bin_code in ordered_bins:
        if remaining <= WEIGHT_TOLERANCE_TONS:
            break
        picks = _pick_batches_weightwise(by_bin[bin_code], remaining)
        if not picks:
            continue
        chosen.extend(picks)
        remaining = max(0.0, remaining - sum(float(b.get("qty") or 0.0) for b in picks))
    return chosen

def _parse_pool_key(pool_key: str) -> Tuple[str, str]:
    parts = str(pool_key or "").split("|")
    if len(parts) >= 3 and parts[0] == "SO_ITEM":
        return parts[1], parts[2]
    return "", ""


def build_bay_first_plate_plan(
    pool_specs: Dict[str, Dict[str, Any]],
    pool_evaluations: Dict[str, Dict[str, Any]],
    layout_map: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Build a minimum-truck-movement, direct-crane loading plan.

    Final operating rule:
      * Status=FG decides material readiness.
      * One truck stop per BAY whenever possible.
      * Within that bay, selected plates remain in their CURRENT storage bins.
      * Bay cranes pick/load those plates directly to the truck at the chosen LP.
      * No LP anchor/staging bin is a mandatory intermediate plate destination.
      * Add another truck stop only when another bay is genuinely required to satisfy
        an SO/item pool.
      * Select only enough batches to cover the current vehicle requirement.

    ``layout_map`` remains in the signature for backward compatibility with the
    service builder, but direct-crane planning deliberately does not create a target
    staging-bin movement from yard geometry.
    """
    del layout_map
    pool_data: Dict[str, Dict[str, Any]] = {}
    all_candidate_bays: set[str] = set()

    for pool_key, spec in pool_specs.items():
        evaluation = pool_evaluations.get(pool_key) or {}
        required = max(0.0, float(spec.get("required_qty_known") or 0.0))
        eligible = [
            dict(b) for b in (evaluation.get("batches") or [])
            if b.get("classification") == "FG"
            and not b.get("special_category")
            and float(b.get("qty") or 0.0) > 0
        ]
        by_bay: Dict[str, float] = defaultdict(float)
        unrouted = 0.0
        for batch in eligible:
            bay = _batch_bay(batch)
            if bay:
                by_bay[bay] += float(batch.get("qty") or 0.0)
                all_candidate_bays.add(bay)
            else:
                unrouted += float(batch.get("qty") or 0.0)
        pool_data[pool_key] = {
            "required": required,
            "required_complete": bool(spec.get("required_qty_complete")),
            "eligible": eligible,
            "by_bay": dict(by_bay),
            "unrouted": unrouted,
        }

    # If every usable FG batch has a blank/non-standard bin, keep a deterministic
    # truck destination rather than converting storage-text quality into a material hold.
    if not all_candidate_bays:
        all_candidate_bays.add(_loading_bay(DEFAULT_FALLBACK_LP) or "EF")

    ordered_candidates = [bay for bay in BAY_ORDER if bay in all_candidate_bays]
    ordered_candidates += sorted(all_candidate_bays - set(ordered_candidates))
    required_pools = [
        (key, data) for key, data in pool_data.items()
        if data["required_complete"] and data["required"] > WEIGHT_TOLERANCE_TONS
    ]

    # First minimise the number of BAYS that the truck must visit. Within the same bay
    # there is never an additional truck stop just because plates belong to another LP
    # service territory.
    selected_bays: List[str] = []
    if required_pools:
        best_combo: Optional[Tuple[str, ...]] = None
        best_key: Optional[Tuple[Any, ...]] = None
        for count in range(1, len(ordered_candidates) + 1):
            for combo in combinations(ordered_candidates, count):
                feasible = True
                for _pool_key, data in required_pools:
                    available = (
                        sum(float(data["by_bay"].get(bay) or 0.0) for bay in combo)
                        + float(data["unrouted"] or 0.0)
                    )
                    if available + WEIGHT_TOLERANCE_TONS < float(data["required"] or 0.0):
                        feasible = False
                        break
                if not feasible:
                    continue
                bay_totals = {
                    bay: sum(float(data["by_bay"].get(bay) or 0.0) for _, data in required_pools)
                    for bay in combo
                }
                dominant = max(bay_totals.values()) if bay_totals else 0.0
                total_known = sum(bay_totals.values())
                # Same number of bays: prefer the strongest material concentration.
                key = (-round(dominant, 6), -round(total_known, 6), tuple(combo))
                if best_key is None or key < best_key:
                    best_key, best_combo = key, combo
            if best_combo is not None:
                break
        if best_combo is not None:
            selected_bays = list(best_combo)

    # Material-hold/provisional cases still show the strongest available bay for
    # planning, but release readiness is determined elsewhere from SO/item FG.
    if not selected_bays:
        bay_totals = {
            bay: sum(float(data["by_bay"].get(bay) or 0.0) for data in pool_data.values())
            for bay in ordered_candidates
        }
        selected_bays = [
            max(
                bay_totals,
                key=lambda b: (
                    bay_totals[b],
                    -BAY_ORDER.index(b) if b in BAY_ORDER else -999,
                ),
            )
        ] if bay_totals else ["EF"]

    bay_strength = {
        bay: sum(float(data["by_bay"].get(bay) or 0.0) for data in pool_data.values())
        for bay in selected_bays
    }
    selected_bays.sort(
        key=lambda bay: (
            -bay_strength.get(bay, 0.0),
            BAY_ORDER.index(bay) if bay in BAY_ORDER else 999,
            bay,
        )
    )

    # Choose ONE truck loading point per selected bay. The LP with the largest current
    # Finished-material concentration is preferred, but plates elsewhere in the same
    # bay are NOT moved to that LP's anchor bin first; cranes load them directly.
    target_lp_by_bay: Dict[str, str] = {}
    for bay in selected_bays:
        allowed_lps = BAY_LOADING_POINTS.get(bay) or [
            BAY_DEFAULT_LP.get(bay) or DEFAULT_FALLBACK_LP
        ]
        lp_weights: Dict[str, float] = {lp: 0.0 for lp in allowed_lps}
        for data in pool_data.values():
            for batch in data["eligible"]:
                if _batch_bay(batch) != bay:
                    continue
                lp = _clean_code(batch.get("loading_point"))
                if lp in lp_weights:
                    lp_weights[lp] += float(batch.get("qty") or 0.0)
        target_lp = max(
            allowed_lps,
            key=lambda lp: (lp_weights.get(lp, 0.0), -allowed_lps.index(lp)),
        )
        if max(lp_weights.values() or [0.0]) <= 0:
            target_lp = BAY_DEFAULT_LP.get(bay) or allowed_lps[0]
        target_lp_by_bay[bay] = target_lp

    route_lps = [target_lp_by_bay[bay] for bay in selected_bays]
    plate_plan: List[Dict[str, Any]] = []
    pool_plans: Dict[str, Dict[str, Any]] = {}
    used_batch_ids: set[str] = set()

    for pool_key, data in pool_data.items():
        required = float(data["required"] or 0.0)
        so_no, so_item = _parse_pool_key(pool_key)
        remaining = required
        selected_for_pool: List[Dict[str, Any]] = []

        # Inside a chosen bay, the truck stays at one LP and the crane can reach plates
        # from the bay's current bins. Therefore choose from the whole bay together so
        # the Batch IDs come from as few source bins as possible; do not force a partial
        # pick from the target LP territory first if one other bin can complete the load.
        for bay in selected_bays:
            if remaining <= WEIGHT_TOLERANCE_TONS:
                break
            bay_candidates = [
                b for b in data["eligible"]
                if b.get("batch_id") not in used_batch_ids and _batch_bay(b) == bay
            ]
            for batch in _pick_batches_to_cover(bay_candidates, remaining):
                batch_id = str(batch.get("batch_id") or "")
                if batch_id in used_batch_ids:
                    continue
                selected_for_pool.append(batch)
                used_batch_ids.add(batch_id)
                remaining = max(0.0, remaining - float(batch.get("qty") or 0.0))

        # Non-standard/blank-bin FG material remains usable. It is attached to
        # the primary selected bay for the truck plan, while the SAP text stays a
        # supervisor data-quality note. No fake staging movement is generated.
        if remaining > WEIGHT_TOLERANCE_TONS:
            unrouted_candidates = [
                b for b in data["eligible"]
                if b.get("batch_id") not in used_batch_ids and not _batch_bay(b)
            ]
            for batch in _pick_batches_to_cover(unrouted_candidates, remaining):
                selected_for_pool.append(batch)
                used_batch_ids.add(str(batch.get("batch_id") or ""))
                remaining = max(0.0, remaining - float(batch.get("qty") or 0.0))

        prepared: List[Dict[str, Any]] = []
        for batch in selected_for_pool:
            source_lp = _clean_code(batch.get("loading_point"))
            actual_source_bay = _batch_bay(batch)
            target_bay = (
                actual_source_bay
                if actual_source_bay in target_lp_by_bay
                else selected_bays[0]
            )
            target_lp = target_lp_by_bay[target_bay]
            current_bin = _clean_code(batch.get("batch_storage_bin"))
            batch_name = batch.get("batch") or batch.get("pk_mat_batch") or "—"

            if current_bin:
                action = (
                    f"Batch {batch_name}: load from {current_bin} when truck is at {target_lp}."
                )
                handling_mode = "DIRECT_CRANE_LOAD"
            else:
                action = (
                    f"Batch {batch_name}: bin is unclear. Supervisor must locate it before loading at {target_lp}."
                )
                handling_mode = "DIRECT_CRANE_LOAD_BIN_REVIEW"

            item = {
                "pool_key": pool_key,
                "so_no": so_no,
                "so_item": so_item,
                "batch_id": batch.get("batch_id"),
                "batch": batch.get("batch") or "",
                "pk_mat_batch": batch.get("pk_mat_batch") or "",
                "material_number": batch.get("material_number") or "",
                "qty": _round_tons(batch.get("qty") or 0.0),
                "current_bin": current_bin,
                "source_loading_point": source_lp,
                "source_bay": actual_source_bay,
                "target_bay": target_bay,
                "target_loading_point": target_lp,
                # Compatibility fields intentionally stay blank/false. An LP anchor is
                # a truck reference, not a mandatory plate staging destination.
                "target_staging_bin": "",
                "move_required": False,
                "pre_shift_required": False,
                "handling_mode": handling_mode,
                "storage_bin_data_warning": bool(batch.get("storage_bin_data_warning")),
                "action": action,
            }
            prepared.append(item)
            plate_plan.append(item)

        pool_route_bays: List[str] = []
        for item in prepared:
            if item["target_bay"] not in pool_route_bays:
                pool_route_bays.append(item["target_bay"])
        if not pool_route_bays:
            pool_route_bays = selected_bays[:1]
        pool_route_lps = [target_lp_by_bay[bay] for bay in pool_route_bays]
        pool_plans[pool_key] = {
            "selected_bays": pool_route_bays,
            "selected_loading_points": pool_route_lps,
            "recommended_loading_point": pool_route_lps[0] if pool_route_lps else None,
            "secondary_loading_points": pool_route_lps[1:],
            "selected_batches": prepared,
            "selected_qty": _round_tons(sum(float(x.get("qty") or 0.0) for x in prepared)),
            "required_qty": _round_tons(required),
            "remaining_shortfall": _round_tons(max(0.0, remaining)),
        }

    # Keep only bays actually represented by selected batches when demand is known.
    used_bays: List[str] = []
    for item in plate_plan:
        bay = str(item.get("target_bay") or "")
        if bay and bay not in used_bays:
            used_bays.append(bay)
    if used_bays:
        selected_bays = sorted(
            used_bays,
            key=lambda bay: (
                -sum(
                    float(x.get("qty") or 0.0)
                    for x in plate_plan
                    if x.get("target_bay") == bay
                ),
                BAY_ORDER.index(bay) if bay in BAY_ORDER else 999,
            ),
        )
        route_lps = [target_lp_by_bay[bay] for bay in selected_bays]

    per_bay: List[Dict[str, Any]] = []
    for stop_no, bay in enumerate(selected_bays, 1):
        lp = target_lp_by_bay[bay]
        items = [x for x in plate_plan if x.get("target_bay") == bay]
        planned_qty = _round_tons(sum(float(x.get("qty") or 0.0) for x in items))
        current_bins = sorted({str(x.get("current_bin") or "") for x in items if x.get("current_bin")})
        per_bay.append({
            "stop_no": stop_no,
            "bay": bay,
            "loading_point": lp,
            "target_staging_bin": "",
            "planned_qty": planned_qty,
            "move_qty": 0.0,
            "batch_count": len(items),
            "move_count": 0,
            "pre_shift_count": 0,
            "pre_shift_weight": 0.0,
            "direct_crane_count": len(items),
            "direct_crane_weight": planned_qty,
            "current_bins": current_bins,
        })

    truck_stops = len(route_lps)
    if route_lps:
        truck_action = (
            f"Send truck to {route_lps[0]}."
            if truck_stops == 1
            else f"Send truck to {' → '.join(route_lps)}. Stop once in each required bay."
        )
    else:
        truck_action = "Wait for loading-point confirmation."

    bay_instructions: List[str] = []
    for stop in per_bay:
        bins = stop.get("current_bins") or []
        if bins:
            shown = ", ".join(bins[:5])
            if len(bins) > 5:
                shown += f" + {len(bins) - 5} more"
            bin_text = f" from current bin(s) {shown}"
        else:
            bin_text = " from their current yard locations"
        bay_instructions.append(
            f"At {stop['loading_point']} ({stop['bay']} bay), load {float(stop['planned_qty'] or 0.0):.2f} T"
            f"{bin_text} directly by crane"
        )
    finishing_action = (
        "Yard job: " + "; ".join(bay_instructions)
        + ". Keep these plates in the same bins until loading."
        if bay_instructions
        else "Yard job: load the selected ready plates from their current bins."
    )

    planned_weight = _round_tons(sum(float(x.get("qty") or 0.0) for x in plate_plan))
    return {
        "primary_bay": selected_bays[0] if selected_bays else "",
        "selected_bays": selected_bays,
        "recommended_loading_point": route_lps[0] if route_lps else None,
        "secondary_loading_points": route_lps[1:],
        "selected_loading_points": route_lps,
        "truck_stop_count": truck_stops,
        "split_loading_required": truck_stops > 1,
        "bay_loading_plan": per_bay,
        "target_staging_bins": {},
        "plate_plan": plate_plan,
        "plate_plan_count": len(plate_plan),
        "plate_plan_total_qty": planned_weight,
        # Legacy compatibility fields: pre-staging is no longer part of the operating
        # plan, so these must stay zero even when crane handling is required.
        "plate_move_count": 0,
        "plate_move_weight": 0.0,
        "pre_shift_count": 0,
        "pre_shift_weight": 0.0,
        "direct_crane_batch_count": len(plate_plan),
        "direct_crane_weight": planned_weight,
        "handling_mode": "DIRECT_FROM_CURRENT_BIN",
        "truck_action": truck_action,
        "finishing_action": finishing_action,
        "pool_plans": pool_plans,
    }


# -----------------------------------------------------------------------------
# Material evaluation and real-vehicle grouping
# -----------------------------------------------------------------------------

def _batch_identity(row: Dict[str, Any]) -> str:
    """Return a stable physical-stock identity, independent of CSV row number.

    The SAP extract can repeat the same batch/state on multiple rows (including
    repeated movement-history rows).  A source-row number is therefore not a stock
    identity and must not make duplicate stock look like additional tonnage.
    We keep quantity, status and storage location in the fingerprint so genuinely
    different stock states remain separate.
    """
    raw = "|".join(
        str(row.get(k) or "")
        for k in (
            "so_no", "so_item", "pk_mat_batch", "batch", "material_number",
            "batch_storage_bin", "qty", "status", "slocation",
        )
    )
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]


def evaluate_material_key(
    so_no: str,
    so_item: str,
    material_rows: Sequence[Dict[str, Any]],
    required_qty: float,
    layout_map: Dict[str, Dict[str, Any]],
    routing_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate one SO/item material pool using the live ``Status`` column.

    Material readiness and truck routing are intentionally separate:
      * every non-excluded ``Status=FG`` tonne is ready material,
      * ``Status=WIP`` is not ready,
      * blank/other Status values are UNKNOWN and require a data check,
      * storage position selects the practical LP and direct-crane plan, and
      * a non-standard storage-bin value never converts FG into WIP.
    """
    routing_context = routing_context or _build_lp_routing_context(layout_map, material_rows)
    fg = wip = unknown = excluded = 0.0
    rehandling_fg = storage_data_issue_fg = unrouted_fg = 0.0
    distribution: Dict[str, float] = defaultdict(float)
    wip_distribution: Dict[str, float] = defaultdict(float)
    unknown_distribution: Dict[str, float] = defaultdict(float)
    batches: List[Dict[str, Any]] = []
    unresolved_fg_indexes: List[int] = []

    for source in material_rows:
        qty = max(0.0, float(source.get("qty") or 0.0))
        classification = source.get("classification") or _vehicle_material_classification(source.get("status"))
        excluded_flag, special_category, exclusion_label = is_excluded_for_vehicle_loading(
            source.get("pk_mat_batch"), source.get("material_number")
        )
        route = resolve_bin_loading_point(
            source.get("batch_storage_bin"), layout_map, routing_context, source.get("slocation")
        )
        lp = route.get("loading_point")
        assignment_method = str(route.get("assignment_method") or "DATA_QUALITY_ONLY")
        eligible = False
        exclusion_reason = ""
        handling_note = ""

        if excluded_flag:
            excluded += qty
            exclusion_reason = exclusion_label
        elif classification == "WIP":
            wip += qty
            if lp:
                wip_distribution[str(lp)] += qty
            exclusion_reason = "Status is WIP. Plate is not ready for loading yet."
        elif classification == "UNKNOWN":
            unknown += qty
            if lp:
                unknown_distribution[str(lp)] += qty
            exclusion_reason = "Status must be FG or WIP. Correct the source Status before release."
        elif classification == "FG":
            # Core Vehicle Sequencing rule: Status=FG is ready material regardless of
            # whether the plate is at an LP anchor. Crane rehandling is normal.
            fg += qty
            eligible = True
            if lp:
                distribution[str(lp)] += qty
                if assignment_method == "SERVICE_TERRITORY":
                    handling_note = f"FG plate ready; normally served from {lp}. Load by crane from its current bin."
                else:
                    rehandling_fg += qty
                    if route.get("data_quality_warning"):
                        storage_data_issue_fg += qty
                    handling_note = f"FG plate ready; routed to {lp} from the yard layout/storage area. Load by crane from its current bin."
            else:
                # Keep FG ready. A pool-level dominant route is assigned in a second
                # pass where possible; the bin-text problem is a supervisor note.
                unrouted_fg += qty
                storage_data_issue_fg += qty
                handling_note = "FG plate is ready; storage-bin text needs correction. This does not change FG/WIP status."
        else:
            # Defensive fallback; _vehicle_material_classification currently returns
            # only FG/WIP/UNKNOWN.
            unknown += qty
            exclusion_reason = "Status must be FG or WIP. Correct the source Status before release."

        batches.append(
            {
                "batch_id": _batch_identity(source),
                "batch": source.get("batch") or "",
                "pk_mat_batch": source.get("pk_mat_batch") or "",
                "material_number": source.get("material_number") or "",
                "qty": _round_tons(qty),
                "status": source.get("status") or "",
                # Kept only for old API/detail compatibility; never used for FG/WIP here.
                "material_status": source.get("material_status") or "",
                "classification": classification,
                "special_category": special_category,
                "special_label": special_label(special_category) if special_category else "",
                "batch_storage_bin": source.get("batch_storage_bin") or "",
                "loading_point": lp,
                "operating_bay": _loading_bay(lp),
                "routing_assignment_method": assignment_method,
                "routing_distance": route.get("distance"),
                "storage_bin_data_warning": bool(route.get("data_quality_warning")),
                "eligible_for_loading": bool(eligible),
                "exclusion_reason": exclusion_reason,
                "handling_note": handling_note,
                "fi_rel_text": source.get("fi_rel_text") or "",
                "slocation": source.get("slocation") or "",
                "mvt": source.get("mvt") or "",
                "source_row_no": source.get("source_row_no"),
            }
        )
        if classification == "FG" and not excluded_flag and not lp:
            unresolved_fg_indexes.append(len(batches) - 1)

    # A non-standard/blank bin never changes FG/WIP. Use the dominant route already
    # established by the same SO/item pool so an FG plate can still be served.
    fallback_distribution = distribution or wip_distribution or unknown_distribution
    dominant_pool_lp = None
    if fallback_distribution:
        dominant_pool_lp = sorted(fallback_distribution, key=lambda lp_id: (-fallback_distribution[lp_id], lp_id))[0]
    if dominant_pool_lp:
        for index in unresolved_fg_indexes:
            batch = batches[index]
            qty = max(0.0, float(batch.get("qty") or 0.0))
            batch["loading_point"] = dominant_pool_lp
            batch["operating_bay"] = _loading_bay(dominant_pool_lp)
            batch["routing_assignment_method"] = "POOL_DOMINANT_FALLBACK"
            batch["handling_note"] = (
                f"FG plate ready; non-standard storage value routed with this order's dominant yard flow to {dominant_pool_lp}. "
                "Correct the SAP bin when convenient; do not hold the truck for this reason."
            )
            distribution[dominant_pool_lp] += qty
            rehandling_fg += qty
            unrouted_fg = max(0.0, unrouted_fg - qty)

    recommendation = optimise_loading_points(dict(distribution), required_qty)
    return {
        "so_no": so_no,
        "so_item": so_item,
        "match_found": bool(material_rows),
        "matched_row_count": len(material_rows),
        "fg_weight": _round_tons(fg),
        # Legacy name preserved so older clients keep working; value is Status=FG.
        "finished_status_weight": _round_tons(fg),
        "wip_weight": _round_tons(wip),
        "unknown_status_weight": _round_tons(unknown),
        # Legacy alias preserved; normal UI no longer exposes a separate Blank bucket.
        "blank_weight": _round_tons(unknown),
        "excluded_weight": _round_tons(excluded),
        "unmapped_fg_weight": 0.0,
        "rehandling_fg_weight": _round_tons(rehandling_fg),
        "storage_data_issue_fg_weight": _round_tons(storage_data_issue_fg),
        "unrouted_finished_weight": _round_tons(unrouted_fg),
        "loading_point_distribution": {lp: _round_tons(weight) for lp, weight in sorted(distribution.items())},
        "wip_loading_point_distribution": {lp: _round_tons(weight) for lp, weight in sorted(wip_distribution.items())},
        "unknown_loading_point_distribution": {lp: _round_tons(weight) for lp, weight in sorted(unknown_distribution.items())},
        "blank_loading_point_distribution": {lp: _round_tons(weight) for lp, weight in sorted(unknown_distribution.items())},
        "recommendation": recommendation,
        "batches": batches,
    }

def _choose_status(rows: Sequence[Dict[str, Any]]) -> Tuple[str, List[str], bool]:
    values = [_clean_code(r.get("vehicle_status"))[:1] for r in rows if _clean_code(r.get("vehicle_status"))]
    unique = list(dict.fromkeys(values))
    known = [x for x in unique if x in SOURCE_STATUSES]
    if known:
        chosen = max(known, key=lambda x: STATUS_RANK[x])
    else:
        chosen = unique[-1] if unique else ""
    inconsistent = len(set(known)) > 1 or any(x not in SOURCE_STATUSES for x in unique)
    return chosen, unique, inconsistent


def _best_datetime(rows: Sequence[Dict[str, Any]], date_field: str, time_field: str, prefer: str = "latest") -> Optional[datetime]:
    values = [parse_source_datetime(r.get(date_field), r.get(time_field)) for r in rows]
    valid = [v for v in values if v is not None]
    if not valid:
        return None
    return min(valid) if prefer == "earliest" else max(valid)


def _first_nonblank(rows: Sequence[Dict[str, Any]], field: str) -> str:
    for row in rows:
        value = _clean(row.get(field))
        if value:
            return value
    return ""


def _build_delivery_lines(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for row in rows:
        delivery = _clean(row.get("delivery_no"))
        so_raw = _clean(row.get("so_no"))
        item_raw = _clean(row.get("so_item"))
        # Gate exports sometimes place ``SO|ITEM`` in either one of the two
        # columns. Reuse the same pair normaliser as Source B so a combined value
        # still yields both logical keys instead of leaving SO No blank.
        so_no, so_item = _normalise_so_pair(so_raw, item_raw)
        key = (delivery, so_no, so_item)
        qty = row.get("del_qty")
        if key not in grouped:
            grouped[key] = {
                "delivery_no": delivery,
                "so_no": so_no,
                "so_item": so_item,
                "so_no_source": so_raw,
                "so_item_source": item_raw,
                "qty_values": [],
                "gate_row_numbers": [],
                "material_numbers": [],
            }
        if qty is not None:
            try:
                grouped[key]["qty_values"].append(float(qty))
            except Exception:
                pass
        grouped[key]["gate_row_numbers"].append(row.get("source_row_no"))
        material_no = _clean(row.get("material_number"))
        if material_no and material_no not in grouped[key]["material_numbers"]:
            grouped[key]["material_numbers"].append(material_no)

    lines: List[Dict[str, Any]] = []
    for value in grouped.values():
        qty_values = value.pop("qty_values")
        qty_provided = bool(qty_values)
        # Duplicate gate rows for the same delivery/SO/item must not multiply the
        # required quantity.  The largest reported value is retained.
        required = max(qty_values) if qty_values else None
        value["required_qty"] = round(required, 3) if required is not None else None
        value["qty_provided"] = qty_provided
        value["del_qty_zero"] = qty_provided and abs(float(required or 0.0)) < 1e-9
        lines.append(value)

    lines.sort(key=lambda x: (x["delivery_no"], x["so_no"], x["so_item"]))
    return lines


def _vehicle_key(gate_entry_no: str, vehicle_no: str) -> str:
    return f"{_clean_code(gate_entry_no) or 'NO_GATE'}|{_clean_code(vehicle_no) or 'NO_VEHICLE'}"


def _best_numeric(rows: Sequence[Dict[str, Any]], field: str) -> Optional[float]:
    values: List[float] = []
    for row in rows:
        try:
            value = row.get(field)
            if value is None or _clean(value) == "":
                continue
            values.append(float(value))
        except Exception:
            continue
    if not values:
        return None
    positive = [x for x in values if x > 0]
    return max(positive or values)


def _material_rows_unique(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    output: List[Dict[str, Any]] = []
    for row in rows or []:
        identity = _batch_identity(row)
        if identity in seen:
            continue
        seen.add(identity)
        output.append(dict(row))
    return output


def _resolved_pairs(material_rows: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    pairs = sorted({
        (str(row.get("so_no") or ""), str(row.get("so_item") or ""))
        for row in material_rows
        if row.get("so_no") and row.get("so_item")
    })
    return [{"so_no": so, "so_item": item} for so, item in pairs]


def _reason(code: str, title: str, detail: str, action: str, severity: str = "WARNING") -> Dict[str, str]:
    return {"code": code, "title": title, "detail": detail, "action": action, "severity": severity}


def build_real_vehicles(
    gate_rows: Sequence[Dict[str, Any]],
    material_lookup: Dict[Tuple[str, str], List[Dict[str, Any]]],
    material_delivery_lookup: Dict[str, List[Dict[str, Any]]],
    layout_rows: Sequence[Dict[str, Any]],
    material_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Build physical vehicle journeys and keep routing visible even on data gaps.

    Authoritative matching remains normalized Gate SO No + SO Item.  Delivery No is
    only an opportunistic exact fallback because Source B is not contractually
    required to contain it.  Two conservative recovery paths are also allowed when
    Gate captions drift or one key is absent:

    * SO-only recovery when Source B has exactly one item for that SO.
    * Gate Material Number recovery only when it resolves to exactly one SO/item pair.

    Neither recovery invents delivery quantity, and an ambiguous recovery is blocked.
    """
    layout_map = _normalise_layout_map(layout_rows)
    routing_context = _build_lp_routing_context(layout_map, material_rows or [])

    material_by_so: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    material_by_number: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for source in material_rows or []:
        so_key = str(source.get("so_no") or "")
        material_key = _clean_code(source.get("material_number"))
        if so_key:
            material_by_so[so_key].append(dict(source))
        if material_key:
            material_by_number[material_key].append(dict(source))
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    invalid_gate_rows = 0
    for row in gate_rows:
        gate_no = _clean(row.get("gate_entry_no"))
        vehicle_no = _clean(row.get("vehicle_no"))
        if not gate_no and not vehicle_no:
            invalid_gate_rows += 1
            continue
        grouped[_vehicle_key(gate_no, vehicle_no)].append(dict(row))

    vehicles: List[Dict[str, Any]] = []
    vehicles_matched = 0
    vehicles_unmatched = 0
    lines_total = 0
    lines_so_match = 0
    lines_delivery_match = 0
    lines_so_only_match = 0
    lines_material_number_match = 0
    lines_material_number_ambiguous = 0
    lines_unmatched = 0
    lines_missing_qty = 0

    for key, rows in grouped.items():
        source_status, source_status_values, status_inconsistent = _choose_status(rows)
        gate_dt = _best_datetime(rows, "gate_entry_date", "gate_entry_time", "earliest")
        tare_dt = _best_datetime(rows, "tare_date", "tare_time")
        gross_dt = _best_datetime(rows, "gross_date", "gross_time")
        pgi_dt = _best_datetime(rows, "pgi_date", "pgi_time")
        gate_out_dt = _best_datetime(rows, "gate_out_date", "gate_out_time")

        lines = _build_delivery_lines(rows)
        lines_total += len(lines)
        pool_specs: Dict[str, Dict[str, Any]] = {}
        line_pool_keys: List[Optional[str]] = []
        any_zero_qty = False

        # Resolve every line to a material pool FIRST, regardless of Del Qty.
        # The primary contract is SO No + SO Item.  Fallbacks are deliberately
        # conservative and are accepted only when they identify one unambiguous
        # material pool.
        for line in lines:
            so_no = line.get("so_no") or ""
            so_item = line.get("so_item") or ""
            delivery_key = normalize_delivery_no(line.get("delivery_no"))
            gate_material_numbers = [
                _clean_code(value) for value in (line.get("material_numbers") or [])
                if _clean_code(value)
            ]
            matched_rows: List[Dict[str, Any]] = []
            match_method = "NONE"
            pool_key: Optional[str] = None
            recovery_note = ""
            material_candidate_pairs: List[Dict[str, str]] = []

            if so_no and so_item:
                # This is the only authoritative primary match.  Do not silently
                # override a populated Gate SO/item with another order.
                matched_rows = _material_rows_unique(material_lookup.get((so_no, so_item), []))
                pool_key = f"SO_ITEM|{so_no}|{so_item}"
                match_method = "SO_ITEM" if matched_rows else "SO_ITEM_NOT_FOUND"

            elif so_no and not so_item:
                # Safe recovery: if this SO currently has exactly one SAP item, the
                # missing Gate item is deterministic.
                so_candidates = _material_rows_unique(material_by_so.get(so_no, []))
                pairs = _resolved_pairs(so_candidates)
                if len(pairs) == 1:
                    resolved = pairs[0]
                    so_item = resolved["so_item"]
                    line["so_item"] = so_item
                    matched_rows = _material_rows_unique(material_lookup.get((so_no, so_item), so_candidates))
                    pool_key = f"SO_ITEM|{so_no}|{so_item}"
                    match_method = "SO_ONLY_UNIQUE_ITEM"
                    recovery_note = f"SO Item recovered from the only live SAP item for SO {so_no}."
                else:
                    match_method = "SO_ITEM_MISSING_AMBIGUOUS" if pairs else "SO_ITEM_MISSING_NOT_FOUND"
                    material_candidate_pairs = pairs[:10]

            elif delivery_key:
                # Optional exact fallback only.  The business contract explicitly
                # says Delivery No must not be assumed to exist in Source B.
                delivery_rows = _material_rows_unique(material_delivery_lookup.get(delivery_key, []))
                delivery_pairs = _resolved_pairs(delivery_rows)
                if delivery_rows and len(delivery_pairs) == 1:
                    resolved = delivery_pairs[0]
                    so_no, so_item = resolved["so_no"], resolved["so_item"]
                    line["so_no"], line["so_item"] = so_no, so_item
                    matched_rows = delivery_rows
                    pool_key = f"SO_ITEM|{so_no}|{so_item}"
                    match_method = "DELIVERY_NO_UNIQUE"
                    recovery_note = "SO/Item recovered from an exact, unique Delivery No present in Source B."
                elif delivery_rows:
                    match_method = "DELIVERY_AMBIGUOUS"
                    material_candidate_pairs = delivery_pairs[:10]
                else:
                    match_method = "DELIVERY_NOT_FOUND"

            # Last safe recovery: Gate Material Number.  It is accepted only when
            # all current SAP rows for the supplied material number(s) resolve to
            # one SO/item pair.  This prevents routing a truck to another customer's
            # stock merely because the product code is the same.
            if not matched_rows and not (line.get("so_no") and line.get("so_item")) and gate_material_numbers:
                material_candidates: List[Dict[str, Any]] = []
                for material_key in gate_material_numbers:
                    material_candidates.extend(material_by_number.get(material_key, []))
                material_candidates = _material_rows_unique(material_candidates)

                # If one side of the key is known, constrain candidates by it before
                # assessing uniqueness.
                known_so = str(line.get("so_no") or "")
                known_item = str(line.get("so_item") or "")
                if known_so:
                    material_candidates = [r for r in material_candidates if str(r.get("so_no") or "") == known_so]
                if known_item:
                    material_candidates = [r for r in material_candidates if str(r.get("so_item") or "") == known_item]

                material_pairs = _resolved_pairs(material_candidates)
                material_candidate_pairs = material_pairs[:10]
                if len(material_pairs) == 1:
                    resolved = material_pairs[0]
                    so_no, so_item = resolved["so_no"], resolved["so_item"]
                    line["so_no"], line["so_item"] = so_no, so_item
                    matched_rows = [
                        r for r in material_candidates
                        if str(r.get("so_no") or "") == so_no and str(r.get("so_item") or "") == so_item
                    ]
                    matched_rows = _material_rows_unique(matched_rows)
                    pool_key = f"SO_ITEM|{so_no}|{so_item}"
                    match_method = "MATERIAL_NUMBER_UNIQUE"
                    recovery_note = (
                        "SO/Item recovered from Gate Material Number because the live SAP snapshot "
                        "contains exactly one matching SO/item pair."
                    )
                elif material_candidates:
                    match_method = "MATERIAL_NUMBER_AMBIGUOUS"
                elif match_method in {"NONE", "DELIVERY_NOT_FOUND"}:
                    match_method = "MATERIAL_NUMBER_NOT_FOUND"

            if match_method == "SO_ITEM":
                lines_so_match += 1
            elif match_method == "SO_ONLY_UNIQUE_ITEM" and matched_rows:
                lines_so_only_match += 1
            elif match_method.startswith("DELIVERY") and matched_rows:
                lines_delivery_match += 1
            elif match_method == "MATERIAL_NUMBER_UNIQUE" and matched_rows:
                lines_material_number_match += 1
            else:
                lines_unmatched += 1
                if match_method == "MATERIAL_NUMBER_AMBIGUOUS":
                    lines_material_number_ambiguous += 1

            line["delivery_key"] = delivery_key
            line["match_method"] = match_method
            line["match_recovery_note"] = recovery_note
            line["material_candidate_so_items"] = material_candidate_pairs
            line["resolved_so_items"] = _resolved_pairs(matched_rows)
            line["match_found"] = bool(matched_rows)
            line["material_pool_key"] = pool_key
            line_pool_keys.append(pool_key)

            if line.get("required_qty") is None:
                lines_missing_qty += 1
            any_zero_qty = any_zero_qty or bool(line.get("del_qty_zero"))

            if pool_key is None:
                continue
            spec = pool_specs.setdefault(pool_key, {
                "material_rows": matched_rows,
                "required_qty_known": 0.0,
                "required_qty_complete": True,
                "line_indexes": [],
            })
            # Prefer the non-empty material set when multiple lines resolve to the
            # same logical pool.
            if matched_rows and not spec.get("material_rows"):
                spec["material_rows"] = matched_rows
            spec["line_indexes"].append(len(line_pool_keys) - 1)
            if line.get("required_qty") is None:
                spec["required_qty_complete"] = False
            else:
                spec["required_qty_known"] += max(0.0, float(line.get("required_qty") or 0.0))

        pool_evaluations: Dict[str, Dict[str, Any]] = {}
        for pool_key, spec in pool_specs.items():
            material_rows = _material_rows_unique(spec.get("material_rows") or [])
            # Evaluate material even when the required quantity is unknown.  A zero
            # requirement here means "show material concentration", not "ready".
            evaluation = evaluate_material_key(
                "", "", material_rows, float(spec.get("required_qty_known") or 0.0), layout_map, routing_context
            )
            evaluation["pool_required_qty_known"] = _round_tons(spec.get("required_qty_known") or 0.0)
            evaluation["pool_required_qty_complete"] = bool(spec.get("required_qty_complete"))
            pool_required_qty = float(spec.get("required_qty_known") or 0.0)
            evaluation["pool_ready"] = bool(
                spec.get("required_qty_complete")
                and pool_required_qty > 0
                and evaluation.get("match_found")
                and float(evaluation.get("fg_weight") or 0.0)
                    >= pool_required_qty - WEIGHT_TOLERANCE_TONS
            )
            evaluation["pool_finished_sufficient"] = bool(
                spec.get("required_qty_complete")
                and pool_required_qty > 0
                and evaluation.get("match_found")
                and float(evaluation.get("finished_status_weight") or 0.0)
                    >= pool_required_qty - WEIGHT_TOLERANCE_TONS
            )
            pool_evaluations[pool_key] = evaluation

        matching_problem = not bool(lines)
        invalid_qty = False
        matched_pool_count = 0
        for index, line in enumerate(lines):
            pool_key = line_pool_keys[index] if index < len(line_pool_keys) else None
            evaluation = pool_evaluations.get(pool_key or "")
            if evaluation is None:
                evaluation = evaluate_material_key(
                    line.get("so_no") or "", line.get("so_item") or "", [],
                    float(line.get("required_qty") or 0.0), layout_map, routing_context,
                )
            if evaluation.get("match_found"):
                matched_pool_count += 1
            else:
                matching_problem = True
            if line.get("required_qty") is None:
                invalid_qty = True

            required = float(line.get("required_qty") or 0.0) if line.get("required_qty") is not None else None
            pool_required = float(evaluation.get("pool_required_qty_known") or 0.0)
            shortfall_basis = max(float(required or 0.0), pool_required) if required is not None else pool_required
            shortfall = None if required is None else max(0.0, shortfall_basis - float(evaluation.get("fg_weight") or 0.0))
            rec = evaluation["recommendation"]
            route_available = bool(rec.get("primary"))
            line.update(
                fg_weight=evaluation["fg_weight"],
                finished_status_weight=evaluation.get("finished_status_weight", evaluation["fg_weight"]),
                wip_weight=evaluation["wip_weight"],
                unknown_status_weight=evaluation.get("unknown_status_weight", evaluation.get("blank_weight", 0.0)),
                blank_weight=evaluation.get("unknown_status_weight", evaluation.get("blank_weight", 0.0)),
                excluded_weight=evaluation["excluded_weight"],
                unmapped_fg_weight=0.0,
                rehandling_fg_weight=evaluation.get("rehandling_fg_weight", 0.0),
                storage_data_issue_fg_weight=evaluation.get("storage_data_issue_fg_weight", 0.0),
                unrouted_finished_weight=evaluation.get("unrouted_finished_weight", 0.0),
                finished_qty_sufficient=bool(evaluation.get("pool_finished_sufficient")),
                routing_gap_only=False,
                matched_material_weight=_round_tons(sum(float(b.get("qty") or 0.0) for b in evaluation.get("batches") or [])),
                shortfall=_round_tons(shortfall) if shortfall is not None else None,
                ready=bool(
                    required is not None
                    and required > 0
                    and not line.get("del_qty_zero")
                    and evaluation.get("match_found")
                    and evaluation.get("pool_ready")
                ),
                matched_material_rows=evaluation["matched_row_count"],
                recommended_loading_point=rec["primary"],
                secondary_loading_points=rec["secondary"],
                split_loading_required=bool(rec["split_required"]),
                loading_point_distribution=evaluation["loading_point_distribution"],
                wip_loading_point_distribution=evaluation.get("wip_loading_point_distribution") or {},
                unknown_loading_point_distribution=evaluation.get("unknown_loading_point_distribution") or {},
                blank_loading_point_distribution=evaluation.get("unknown_loading_point_distribution") or evaluation.get("blank_loading_point_distribution") or {},
                routing_available=route_available,
                routing_confidence="CONFIRMED" if required is not None else ("PROVISIONAL" if route_available else "UNAVAILABLE"),
                batches=evaluation["batches"],
                wip_batches=[b for b in evaluation["batches"] if b["classification"] == "WIP" and not b["special_category"]],
            )

        # Aggregate unique material rows across all resolved pools.  This avoids
        # double-counting the same SAP batch when several Gate lines share an SO/item.
        all_batches: Dict[str, Dict[str, Any]] = {}
        for evaluation in pool_evaluations.values():
            for batch in evaluation.get("batches") or []:
                all_batches[batch["batch_id"]] = batch

        overall_fg = overall_wip = overall_unknown = overall_excluded = 0.0
        overall_rehandling = overall_storage_data_issue = overall_unrouted_finished = 0.0
        overall_distribution: Dict[str, float] = defaultdict(float)
        overall_wip_distribution: Dict[str, float] = defaultdict(float)
        for batch in all_batches.values():
            qty = float(batch.get("qty") or 0.0)
            if batch.get("special_category"):
                overall_excluded += qty
            elif batch.get("classification") == "WIP":
                overall_wip += qty
                if batch.get("loading_point"):
                    overall_wip_distribution[str(batch["loading_point"])] += qty
            elif batch.get("classification") == "UNKNOWN":
                overall_unknown += qty
            elif batch.get("classification") == "FG":
                # Every non-excluded Status=FG tonne is ready material. LP
                # assignment only decides the destination / rehandling plan.
                overall_fg += qty
                if batch.get("loading_point"):
                    overall_distribution[str(batch["loading_point"])] += qty
                else:
                    overall_unrouted_finished += qty
                if str(batch.get("routing_assignment_method") or "") != "SERVICE_TERRITORY":
                    overall_rehandling += qty
                if batch.get("storage_bin_data_warning"):
                    overall_storage_data_issue += qty

        overall_required = sum(
            max(0.0, float(line.get("required_qty") or 0.0))
            for line in lines if line.get("required_qty") is not None
        )
        required_qty_complete = bool(lines) and all(line.get("required_qty") is not None for line in lines)
        all_required_pools_ready = bool(pool_specs) and all(
            bool(pool_evaluations.get(pool_key, {}).get("pool_ready"))
            for pool_key in pool_specs
        )
        all_required_pools_finished_sufficient = bool(pool_specs) and all(
            bool(pool_evaluations.get(pool_key, {}).get("pool_finished_sufficient"))
            for pool_key in pool_specs
        )
        # LP geography never blocks material readiness. Truck movement is BAY-FIRST:
        # one loading point per required bay. Selected plates stay in their current bins
        # and are loaded directly by the bay cranes; no staging-bin pre-shift is created.
        routing_map_blocks_release = False
        bay_plan = build_bay_first_plate_plan(pool_specs, pool_evaluations, layout_map)
        recommendation = {
            "primary": bay_plan.get("recommended_loading_point"),
            "secondary": bay_plan.get("secondary_loading_points") or [],
            "selected": bay_plan.get("selected_loading_points") or [],
            "split_required": bool(bay_plan.get("split_loading_required")),
        }
        # Pre-staging movement is deliberately zero in the direct-crane model. Crane
        # handling from current bins is normal loading work and is tracked separately.
        overall_rehandling = float(bay_plan.get("pre_shift_weight") or 0.0)
        # IMPORTANT: readiness belongs to each material pool (SO/item), not to the
        # vehicle's grand total.  Surplus FG for one order cannot cover a shortage on
        # another order.  The old grand-total subtraction could therefore show
        # "shortfall 0.00 T" while the vehicle still correctly remained on hold.
        # Sum shortage once per resolved pool, then add required quantity on any line
        # that could not be resolved to a material pool at all.
        if required_qty_complete:
            pool_shortfall = 0.0
            for pool_key, spec in pool_specs.items():
                evaluation = pool_evaluations.get(pool_key) or {}
                pool_required = max(0.0, float(spec.get("required_qty_known") or 0.0))
                pool_available_fg = max(0.0, float(evaluation.get("fg_weight") or 0.0))
                pool_shortfall += max(0.0, pool_required - pool_available_fg)
            unresolved_required = sum(
                max(0.0, float(line.get("required_qty") or 0.0))
                for index, line in enumerate(lines)
                if not (line_pool_keys[index] if index < len(line_pool_keys) else None)
            )
            overall_shortfall = pool_shortfall + unresolved_required
        else:
            overall_shortfall = None

        # Apply the bay-first route to each delivery/SO-item line. Secondary loading
        # points now mean different BAYS only; same-bay plates are moved by Finishing.
        for index, line in enumerate(lines):
            pool_key = line_pool_keys[index] if index < len(line_pool_keys) else None
            pool_plan = (bay_plan.get("pool_plans") or {}).get(pool_key or "") or {}
            if pool_plan:
                line["recommended_loading_point"] = pool_plan.get("recommended_loading_point")
                line["secondary_loading_points"] = pool_plan.get("secondary_loading_points") or []
                line["selected_loading_points"] = pool_plan.get("selected_loading_points") or []
                line["split_loading_required"] = len(line["selected_loading_points"]) > 1
                line["selected_plate_plan"] = pool_plan.get("selected_batches") or []
                line["selected_plate_qty"] = pool_plan.get("selected_qty") or 0.0
                line["selected_bays"] = pool_plan.get("selected_bays") or []
                line["routing_available"] = bool(pool_plan.get("recommended_loading_point"))
                line["routing_confidence"] = "CONFIRMED" if line.get("required_qty") is not None else ("PROVISIONAL" if line["routing_available"] else "UNAVAILABLE")

        missing_identity = not _clean(rows[0].get("vehicle_no")) or not _clean(rows[0].get("gate_entry_no"))
        missing_so_item_lines = sum(1 for line in lines if not line.get("so_no") or not line.get("so_item"))
        delivery_fallback_lines = sum(1 for line in lines if str(line.get("match_method") or "").startswith("DELIVERY") and line.get("match_found"))
        no_finished_material = overall_fg <= WEIGHT_TOLERANCE_TONS
        pgi_status_text = _first_nonblank(rows, "pgi_status").strip().upper()
        pgi_complete_evidence = bool(
            pgi_dt and pgi_status_text in {"C", "COMPLETE", "COMPLETED", "DONE", "POSTED"}
        )
        pgi_status_conflict = bool(source_status == "W" and pgi_complete_evidence)

        reasons: List[Dict[str, str]] = []
        if status_inconsistent:
            reasons.append(_reason(
                "STATUS_CONFLICT", "Conflicting vehicle journey stages",
                "Gate rows for this journey contain more than one stage: "
                + ", ".join(_status_label(value) for value in source_status_values)
                + ".",
                "Verify the current journey stage in the Gate sheet before routing.", "CRITICAL",
            ))
        if missing_identity:
            reasons.append(_reason(
                "MISSING_JOURNEY_ID", "Gate Entry or Vehicle No is missing",
                "The physical journey cannot be identified reliably.",
                "Correct Gate Entry No / Vehicle No in the Gate sheet.", "CRITICAL",
            ))
        if matching_problem:
            missing_lines = [line for line in lines if not line.get("match_found")]
            examples = ", ".join(
                f"Del {line.get('delivery_no') or '—'} / SO {line.get('so_no') or '—'} / Item {line.get('so_item') or '—'}"
                for line in missing_lines[:3]
            )
            if not lines:
                detail = "No delivery / SO line could be built from the Gate rows for this journey."
                action = "Verify that Delivery No is present in the Gate feed for this vehicle, then refresh."
                code = "GATE_DELIVERY_DATA_MISSING"
                title = "Gate delivery data is missing"
            elif missing_so_item_lines:
                ambiguous_material_lines = [
                    line for line in missing_lines
                    if line.get("match_method") == "MATERIAL_NUMBER_AMBIGUOUS"
                ]
                if ambiguous_material_lines:
                    detail = (
                        f"Gate SO/Item is missing on {missing_so_item_lines} line(s). "
                        "Gate Material Number was found, but it maps to more than one live SAP SO/item pair, "
                        f"so routing would be unsafe. Affected: {examples}."
                    )
                    action = (
                        "Populate/publish the SO Number and SO Item columns in the Gate feed. "
                        "Vehicle Sequencing will not guess between multiple orders sharing a Material Number."
                    )
                    code = "GATE_SO_ITEM_AMBIGUOUS"
                    title = "Gate SO/Item is required for a safe SAP match"
                else:
                    detail = (
                        f"No usable Gate SO/Item could be recovered for {missing_so_item_lines} line(s): {examples}. "
                        "Delivery No is retained for traceability but is not an authoritative SAP join key."
                    )
                    action = (
                        "Ensure Source A publishes SO Number + SO Item (or a combined SO/Item field) and Del Qty. "
                        "The parser now accepts common captions such as Sales Doc, POSNR, Dlv Qty, SO/Item, and their variants."
                    )
                    code = "GATE_SAP_JOIN_MISSING"
                    title = "Gate → SAP SO/Item join is incomplete"
            else:
                detail = f"No current SAP material rows were found for: {examples}."
                action = "Verify SO No / SO Item formatting and that the order exists in the live SAP material feed."
                code = "SAP_MATERIAL_NOT_FOUND"
                title = "SAP material match not found"
            reasons.append(_reason(code, title, detail, action, "CRITICAL" if source_status == "T" else "WARNING"))
        if invalid_qty:
            reasons.append(_reason(
                "REQUIRED_QTY_MISSING", "Delivery quantity is missing",
                f"{sum(1 for line in lines if line.get('required_qty') is None)} delivery line(s) have no recognised Del Qty. Material has still been evaluated so a provisional LP can be shown.",
                "Confirm Del Qty in the Gate feed before releasing a tare-complete vehicle to loading.", "WARNING",
            ))
        if pgi_status_conflict:
            reasons.append(_reason(
                "PGI_STATUS_CONFLICT", "Billing is complete but the Gate journey stage is stale",
                f"Gate data contains PGI timestamp {_iso_or_none(pgi_dt) or '—'} with PGI Status {pgi_status_text or '—'}, while the truck stage still shows Loading Done - PGI Pending.",
                "Treat billing/PGI as completed for the operational action and correct the stale journey stage in the Gate feed.", "WARNING",
            ))
        unknown_status_problem = overall_unknown > WEIGHT_TOLERANCE_TONS
        if unknown_status_problem and source_status in {"I", "T"}:
            reasons.append(_reason(
                "MATERIAL_STATUS_UNKNOWN",
                "Plate Status needs correction",
                f"{_round_tons(overall_unknown):.2f} T of matched material does not have Status FG or WIP.",
                "Correct the material sheet Status to FG or WIP before releasing this truck.",
                "CRITICAL" if source_status == "T" else "WARNING",
            ))

        if overall_storage_data_issue > WEIGHT_TOLERANCE_TONS and source_status in {"I", "T"}:
            reasons.append(_reason(
                "STORAGE_BIN_DATA_QUALITY",
                "Some FG plates use non-standard storage-bin values",
                f"{_round_tons(overall_storage_data_issue):.2f} T of Status=FG material required a yard-layout, family or order-flow fallback for LP routing. Status=FG remains ready material and this does not create a material hold.",
                "Follow the recommended loading point. Correct the SAP storage-bin text during normal data housekeeping; crane rehandling is expected.",
                "INFO",
            ))
        if all_required_pools_ready and overall_required > 0 and not recommendation.get("primary") and source_status in {"I", "T"}:
            reasons.insert(0, _reason(
                "LOADING_ROUTE_DATA_REQUIRED",
                "FG material is ready, but the loading destination cannot be derived from the current storage data",
                f"Status=FG is {_round_tons(overall_fg):.2f} T for {_round_tons(overall_required):.2f} T required, but all usable storage-bin values for this vehicle are blank or non-standard.",
                "Confirm the vehicle's loading point from the yard supervisor. Do not treat this as a Finishing shortage.",
                "WARNING",
            ))
        if source_status in {"I", "T"} and no_finished_material and overall_wip > 0 and not matching_problem:
            reasons.append(_reason(
                "FG_NOT_READY", "Matched material is not FG yet",
                f"Matched WIP is {_round_tons(overall_wip):.2f} T and no Status=FG stock is currently available for the required SO/item.",
                "Finishing team should prioritize the listed WIP batches; keep the vehicle on hold.", "CRITICAL" if source_status == "T" else "WARNING",
            ))

        if source_status == "W":
            # PGI date + status C is stronger operational evidence than a stale W flag.
            # Keep the source letter visible for audit, but do not issue a false PGI delay.
            derived_state = "SECURITY_RELEASE" if pgi_complete_evidence else "PGI_REQUIRED"
        elif source_status == "G":
            derived_state = "SECURITY_RELEASE"
        elif source_status == "O":
            derived_state = "COMPLETED"
        elif source_status not in {"I", "T"}:
            derived_state = "REVIEW_REQUIRED"
        elif status_inconsistent or missing_identity:
            derived_state = "REVIEW_REQUIRED"
        elif any_zero_qty:
            derived_state = "URGENT_HOLD_FOR_FINISHING" if source_status == "T" else "HOLD_FOR_FINISHING"
        elif matching_problem or invalid_qty or unknown_status_problem:
            # Keep the LP recommendation, if material was resolved, but do not claim
            # SEND NOW without a trustworthy required quantity / complete join.
            derived_state = "REVIEW_REQUIRED"
        elif all_required_pools_ready and overall_required > 0 and recommendation.get("primary"):
            derived_state = "SEND_TO_LOADING_POINT" if source_status == "T" else "PLAN_LOADING_POINT"
        elif all_required_pools_ready and overall_required > 0:
            # Material is ready but every relevant storage value is unusable for route
            # derivation. This is a rare data review, never a Finishing hold.
            derived_state = "REVIEW_REQUIRED"
        else:
            derived_state = "URGENT_HOLD_FOR_FINISHING" if source_status == "T" else "HOLD_FOR_FINISHING"

        if lines and all(line.get("match_found") for line in lines):
            vehicles_matched += 1
        else:
            vehicles_unmatched += 1

        recommended_lp = recommendation.get("primary")
        if derived_state == "PGI_REQUIRED":
            decision_summary = "DO PGI"
        elif derived_state == "SECURITY_RELEASE":
            decision_summary = "SEND TO GATE"
        elif derived_state == "COMPLETED":
            decision_summary = "DONE - GATE OUT"
        elif derived_state == "SEND_TO_LOADING_POINT":
            decision_summary = f"SEND TO {' -> '.join(bay_plan.get('selected_loading_points') or [recommended_lp or 'LOADING POINT'])}"
        elif derived_state == "PLAN_LOADING_POINT":
            decision_summary = f"KEEP READY FOR {' -> '.join(bay_plan.get('selected_loading_points') or [recommended_lp or 'LOADING POINT'])}"
        elif derived_state == "REVIEW_REQUIRED" and recommended_lp:
            decision_summary = f"CHECK DATA - POSSIBLE ROUTE {recommended_lp}"
        elif derived_state in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"}:
            decision_summary = "WAIT - PLATES NOT READY"
        elif reasons:
            decision_summary = reasons[0]["title"].upper()
        else:
            decision_summary = derived_state.replace("_", " ")

        matched_material_weight = sum(float(b.get("qty") or 0.0) for b in all_batches.values())
        vehicle: Dict[str, Any] = {
            "vehicle_key": key,
            "gate_entry_no": _first_nonblank(rows, "gate_entry_no"),
            "vehicle_no": _first_nonblank(rows, "vehicle_no"),
            "source_vehicle_status": source_status,
            "source_vehicle_status_label": _status_label(source_status),
            "effective_vehicle_status": "G" if pgi_status_conflict else source_status,
            "effective_vehicle_status_label": _status_label("G" if pgi_status_conflict else source_status),
            "source_status_values": source_status_values,
            "source_status_value_labels": [_status_label(value) for value in source_status_values],
            "derived_action_state": derived_state,
            "decision_summary": decision_summary,
            "decision_reasons": reasons,
            "gate_entry_datetime": _iso_or_none(gate_dt),
            "tare_datetime": _iso_or_none(tare_dt),
            "gross_datetime": _iso_or_none(gross_dt),
            "pgi_datetime": _iso_or_none(pgi_dt),
            "gate_out_datetime": _iso_or_none(gate_out_dt),
            "pgi_status": _first_nonblank(rows, "pgi_status"),
            "customer": _first_nonblank(rows, "sold_to_party") or _first_nonblank(rows, "ship_to_party_name"),
            "ship_to_party_name": _first_nonblank(rows, "ship_to_party_name"),
            "ship_city": _first_nonblank(rows, "ship_to_city"),
            "transporter_code": _first_nonblank(rows, "transporter_code"),
            "transport_type": _first_nonblank(rows, "transport_type"),
            "loading_flag": _first_nonblank(rows, "loading_flag"),
            "plant": _first_nonblank(rows, "plant"),
            "gate_wb_weight_tons": _round_tons(_best_numeric(rows, "wb_weight_tons")) if _best_numeric(rows, "wb_weight_tons") is not None else None,
            "gate_tare_weight_tons": _round_tons(_best_numeric(rows, "tare_weight_tons")) if _best_numeric(rows, "tare_weight_tons") is not None else None,
            "gate_wb_weight_raw": _first_nonblank(rows, "wb_weight_raw"),
            "gate_tare_weight_raw": _first_nonblank(rows, "tare_weight_raw"),
            "deliveries": lines,
            "overall_required_qty": _round_tons(overall_required),
            "overall_required_qty_complete": required_qty_complete,
            "overall_matched_material_weight": _round_tons(matched_material_weight),
            "overall_fg_weight": _round_tons(overall_fg),
            "overall_finished_status_weight": _round_tons(overall_fg),
            "overall_wip_weight": _round_tons(overall_wip),
            "overall_unknown_status_weight": _round_tons(overall_unknown),
            "overall_blank_weight": _round_tons(overall_unknown),
            "overall_excluded_weight": _round_tons(overall_excluded),
            "overall_unmapped_fg_weight": 0.0,
            "overall_rehandling_fg_weight": _round_tons(overall_rehandling),
            "overall_storage_data_issue_fg_weight": _round_tons(overall_storage_data_issue),
            "overall_unrouted_finished_weight": _round_tons(overall_unrouted_finished),
            "overall_shortfall": _round_tons(overall_shortfall) if overall_shortfall is not None else None,
            "ready": bool(
                all_required_pools_ready and overall_required > 0 and required_qty_complete
                and not any_zero_qty and not matching_problem
            ),
            "recommended_loading_point": recommended_lp,
            "secondary_loading_points": recommendation["secondary"],
            "selected_loading_points": recommendation["selected"],
            "split_loading_required": bool(recommendation["split_required"]),
            "primary_loading_bay": bay_plan.get("primary_bay") or "",
            "selected_bays": bay_plan.get("selected_bays") or [],
            "truck_stop_count": int(bay_plan.get("truck_stop_count") or 0),
            "bay_loading_plan": bay_plan.get("bay_loading_plan") or [],
            "target_staging_bins": bay_plan.get("target_staging_bins") or {},
            "plate_plan": bay_plan.get("plate_plan") or [],
            "plate_plan_count": int(bay_plan.get("plate_plan_count") or 0),
            "plate_plan_total_qty": _round_tons(bay_plan.get("plate_plan_total_qty") or 0.0),
            "plate_move_count": 0,
            "plate_move_weight": 0.0,
            "pre_shift_count": int(bay_plan.get("pre_shift_count") or 0),
            "pre_shift_weight": _round_tons(bay_plan.get("pre_shift_weight") or 0.0),
            "direct_crane_batch_count": int(bay_plan.get("direct_crane_batch_count") or 0),
            "direct_crane_weight": _round_tons(bay_plan.get("direct_crane_weight") or 0.0),
            "handling_mode": bay_plan.get("handling_mode") or "DIRECT_FROM_CURRENT_BIN",
            "truck_action": bay_plan.get("truck_action") or "",
            "finishing_action": bay_plan.get("finishing_action") or "",
            "loading_point_distribution": {lp: _round_tons(w) for lp, w in sorted(overall_distribution.items())},
            "wip_loading_point_distribution": {lp: _round_tons(w) for lp, w in sorted(overall_wip_distribution.items())},
            "routing_confidence": "CONFIRMED" if required_qty_complete and recommended_lp else ("PROVISIONAL" if recommended_lp else "UNAVAILABLE"),
            "batch_count": len(all_batches),
            "primary_bins": sorted({b["batch_storage_bin"] for b in all_batches.values() if b["eligible_for_loading"]})[:12],
            "active_alerts": [],
            "validation": {
                "status_inconsistent": status_inconsistent,
                "missing_identity": missing_identity,
                "invalid_delivery_quantity": invalid_qty,
                "missing_required_quantity": invalid_qty,
                "missing_material_match": matching_problem,
                "missing_so_item_lines": missing_so_item_lines,
                "delivery_fallback_lines": delivery_fallback_lines,
                "del_qty_zero": any_zero_qty,
                "unmapped_fg_weight": 0.0,
                "rehandling_fg_weight": _round_tons(overall_rehandling),
                "storage_data_issue_fg_weight": _round_tons(overall_storage_data_issue),
                "unrouted_finished_weight": _round_tons(overall_unrouted_finished),
                "routing_map_blocks_release": False,
                "pgi_status_conflict": pgi_status_conflict,
            },
            "match_summary": {
                "delivery_lines": len(lines),
                "matched_lines": matched_pool_count,
                "missing_qty_lines": sum(1 for line in lines if line.get("required_qty") is None),
                "delivery_fallback_lines": delivery_fallback_lines,
                "matched_material_weight": _round_tons(matched_material_weight),
            },
            "tat": {
                "t_to_w_minutes": _minutes_between(_iso_or_none(tare_dt), _iso_or_none(gross_dt)),
                "w_to_g_minutes": _minutes_between(_iso_or_none(gross_dt), _iso_or_none(pgi_dt)),
                "g_to_o_minutes": _minutes_between(_iso_or_none(pgi_dt), _iso_or_none(gate_out_dt)),
                "t_to_o_minutes": _minutes_between(_iso_or_none(tare_dt), _iso_or_none(gate_out_dt)),
            },
        }
        if derived_state == "PGI_REQUIRED":
            vehicle["elapsed_alert_minutes"] = _elapsed_minutes(vehicle["gross_datetime"])
        elif source_status == "T":
            vehicle["elapsed_alert_minutes"] = _elapsed_minutes(vehicle["tare_datetime"])
        elif derived_state == "SECURITY_RELEASE":
            vehicle["elapsed_alert_minutes"] = _elapsed_minutes(vehicle["pgi_datetime"])
        else:
            vehicle["elapsed_alert_minutes"] = None
        vehicles.append(vehicle)

    debug = {
        "gate_rows_valid_for_grouping": len(gate_rows) - invalid_gate_rows,
        "gate_rows_invalid_for_grouping": invalid_gate_rows,
        "unique_vehicles": len(vehicles),
        "vehicles_matched": vehicles_matched,
        "vehicles_unmatched": vehicles_unmatched,
        "delivery_lines_total": lines_total,
        "delivery_lines_matched_by_so_item": lines_so_match,
        "delivery_lines_matched_by_so_only": lines_so_only_match,
        "delivery_lines_matched_by_delivery": lines_delivery_match,
        "delivery_lines_matched_by_material_number": lines_material_number_match,
        "delivery_lines_material_number_ambiguous": lines_material_number_ambiguous,
        "delivery_lines_unmatched": lines_unmatched,
        "delivery_lines_missing_qty": lines_missing_qty,
        "t_vehicles": sum(1 for v in vehicles if v.get("source_vehicle_status") == "T"),
        "t_vehicles_with_lp": sum(1 for v in vehicles if v.get("source_vehicle_status") == "T" and v.get("recommended_loading_point")),
        "layout_bins_available": len(layout_map),
        "layout_bins_routed": int(routing_context.get("layout_bins_routed") or 0),
        "layout_route_coverage_pct": round(
            100.0 * float(routing_context.get("layout_bins_routed") or 0) / max(1, len(layout_map)), 1
        ),
    }
    return vehicles, debug


def _vehicle_pool_plan_inputs(
    vehicle: Dict[str, Any],
    unavailable_batch_ids: Optional[set[str]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Rebuild the SO/item planning inputs from a full vehicle payload.

    ``unavailable_batch_ids`` contains physical FG batches already reserved for
    earlier vehicles in this same snapshot.  Those batches are removed before a new
    plan is built, so one Batch ID cannot be promised to two trucks.
    """
    unavailable = set(unavailable_batch_ids or set())
    pool_specs: Dict[str, Dict[str, Any]] = {}
    pool_batches: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)

    for line in vehicle.get("deliveries") or []:
        pool_key = str(line.get("material_pool_key") or "")
        if not pool_key or not line.get("match_found") or line.get("required_qty") is None:
            continue
        spec = pool_specs.setdefault(pool_key, {
            "required_qty_known": 0.0,
            "required_qty_complete": True,
            "line_indexes": [],
        })
        spec["required_qty_known"] += max(0.0, float(line.get("required_qty") or 0.0))

        for batch in line.get("batches") or []:
            batch_id = str(batch.get("batch_id") or "")
            if not batch_id or batch_id in unavailable:
                continue
            pool_batches[pool_key].setdefault(batch_id, dict(batch))

    pool_evaluations = {
        pool_key: {"batches": list(pool_batches.get(pool_key, {}).values())}
        for pool_key in pool_specs
    }
    return pool_specs, pool_evaluations


def _usable_finished_batches(evaluation: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        dict(batch) for batch in (evaluation.get("batches") or [])
        if batch.get("classification") == "FG"
        and not batch.get("special_category")
        and float(batch.get("qty") or 0.0) > 0
    ]


def _apply_reserved_plate_plan(vehicle: Dict[str, Any], plan: Dict[str, Any]) -> None:
    """Replace the tentative vehicle plan with the exact batches reserved in priority order."""
    selected_lps = list(plan.get("selected_loading_points") or [])
    recommended_lp = plan.get("recommended_loading_point")
    vehicle["recommended_loading_point"] = recommended_lp
    vehicle["secondary_loading_points"] = list(plan.get("secondary_loading_points") or [])
    vehicle["selected_loading_points"] = selected_lps
    vehicle["split_loading_required"] = bool(plan.get("split_loading_required"))
    vehicle["primary_loading_bay"] = plan.get("primary_bay") or ""
    vehicle["selected_bays"] = list(plan.get("selected_bays") or [])
    vehicle["truck_stop_count"] = int(plan.get("truck_stop_count") or 0)
    vehicle["bay_loading_plan"] = list(plan.get("bay_loading_plan") or [])
    vehicle["target_staging_bins"] = dict(plan.get("target_staging_bins") or {})
    vehicle["plate_plan"] = list(plan.get("plate_plan") or [])
    vehicle["plate_plan_count"] = int(plan.get("plate_plan_count") or 0)
    vehicle["plate_plan_total_qty"] = _round_tons(plan.get("plate_plan_total_qty") or 0.0)
    vehicle["plate_move_count"] = 0
    vehicle["plate_move_weight"] = 0.0
    vehicle["pre_shift_count"] = int(plan.get("pre_shift_count") or 0)
    vehicle["pre_shift_weight"] = _round_tons(plan.get("pre_shift_weight") or 0.0)
    vehicle["direct_crane_batch_count"] = int(plan.get("direct_crane_batch_count") or 0)
    vehicle["direct_crane_weight"] = _round_tons(plan.get("direct_crane_weight") or 0.0)
    vehicle["handling_mode"] = plan.get("handling_mode") or "DIRECT_FROM_CURRENT_BIN"
    vehicle["truck_action"] = plan.get("truck_action") or "Wait for loading-point confirmation."
    vehicle["finishing_action"] = plan.get("finishing_action") or "Yard job: load the selected ready plates from their current bins."
    vehicle["routing_confidence"] = "CONFIRMED" if recommended_lp else "UNAVAILABLE"

    pool_plans = plan.get("pool_plans") or {}
    for line in vehicle.get("deliveries") or []:
        pool_key = str(line.get("material_pool_key") or "")
        pool_plan = pool_plans.get(pool_key) or {}
        if not pool_plan:
            continue
        line["recommended_loading_point"] = pool_plan.get("recommended_loading_point")
        line["secondary_loading_points"] = list(pool_plan.get("secondary_loading_points") or [])
        line["selected_loading_points"] = list(pool_plan.get("selected_loading_points") or [])
        line["split_loading_required"] = len(line["selected_loading_points"]) > 1
        line["selected_plate_plan"] = list(pool_plan.get("selected_batches") or [])
        line["selected_plate_qty"] = _round_tons(pool_plan.get("selected_qty") or 0.0)
        line["selected_bays"] = list(pool_plan.get("selected_bays") or [])
        line["routing_available"] = bool(pool_plan.get("recommended_loading_point"))
        line["routing_confidence"] = "CONFIRMED" if line["routing_available"] else "UNAVAILABLE"

    route_text = " → ".join(selected_lps or ([recommended_lp] if recommended_lp else []))
    if vehicle.get("derived_action_state") == "SEND_TO_LOADING_POINT":
        vehicle["decision_summary"] = f"SEND TO {route_text or 'LOADING POINT'}"
    elif vehicle.get("derived_action_state") == "PLAN_LOADING_POINT":
        vehicle["decision_summary"] = f"KEEP READY FOR {route_text or 'LOADING POINT'}"


def _clear_tentative_plan_for_shared_wait(vehicle: Dict[str, Any]) -> None:
    """Remove a pre-guard plan so a waiting truck never looks as if batches are assigned to it."""
    vehicle["recommended_loading_point"] = None
    vehicle["secondary_loading_points"] = []
    vehicle["selected_loading_points"] = []
    vehicle["split_loading_required"] = False
    vehicle["primary_loading_bay"] = ""
    vehicle["selected_bays"] = []
    vehicle["truck_stop_count"] = 0
    vehicle["bay_loading_plan"] = []
    vehicle["target_staging_bins"] = {}
    vehicle["plate_plan"] = []
    vehicle["plate_plan_count"] = 0
    vehicle["plate_plan_total_qty"] = 0.0
    vehicle["plate_move_count"] = 0
    vehicle["plate_move_weight"] = 0.0
    vehicle["pre_shift_count"] = 0
    vehicle["pre_shift_weight"] = 0.0
    vehicle["direct_crane_batch_count"] = 0
    vehicle["direct_crane_weight"] = 0.0
    vehicle["routing_confidence"] = "WAITING_FOR_EARLIER_TRUCK"
    for line in vehicle.get("deliveries") or []:
        line["recommended_loading_point"] = None
        line["secondary_loading_points"] = []
        line["selected_loading_points"] = []
        line["split_loading_required"] = False
        line["selected_plate_plan"] = []
        line["selected_plate_qty"] = 0.0
        line["selected_bays"] = []
        line["routing_available"] = False
        line["routing_confidence"] = "WAITING_FOR_EARLIER_TRUCK"


def apply_shared_pool_demand_guard(
    vehicles: Sequence[Dict[str, Any]],
    reserved_preseed: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Reserve actual FG Batch IDs so the same plate cannot be promised twice.

    Priority remains the same as the yard sequence: Tare Done first, oldest tare first;
    then Entered/Before Tare, oldest entry first.  Only vehicles that are otherwise
    material-ready reserve batches. A vehicle already waiting for WIP/blank/missing data
    does not lock FG plates and block another truck unnecessarily.

    Reservation is rebuilt from live Gate/SAP data on every snapshot. Nothing is written
    back to SAP; this is a deterministic control-tower reservation for the current board.
    """
    candidates = [
        vehicle for vehicle in vehicles
        if vehicle.get("source_vehicle_status") in {"I", "T"}
        and vehicle.get("derived_action_state") in {"SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"}
        # Dispatch-approved batches are never re-selected or re-allocated here.
        and not vehicle.get("do_plan_authoritative")
    ]
    candidates.sort(key=lambda vehicle: (
        0 if vehicle.get("source_vehicle_status") == "T" else 1,
        _sort_time(vehicle.get("tare_datetime") if vehicle.get("source_vehicle_status") == "T" else vehicle.get("gate_entry_datetime")),
        str(vehicle.get("vehicle_no") or ""),
    ))

    # Count how many otherwise-ready trucks currently ask for each SO/item pool.
    pool_request_count: Dict[str, int] = defaultdict(int)
    for vehicle in candidates:
        seen_pools: set[str] = set()
        for line in vehicle.get("deliveries") or []:
            pool_key = str(line.get("material_pool_key") or "")
            if pool_key and line.get("match_found") and line.get("required_qty") is not None:
                seen_pools.add(pool_key)
        for pool_key in seen_pools:
            pool_request_count[pool_key] += 1

    # Batches approved by a linked Created DO are already promised to that truck.
    reserved_batch_ids: set[str] = set(reserved_preseed or {})
    reservation_owner_by_batch: Dict[str, Dict[str, Any]] = dict(reserved_preseed or {})
    contention_vehicles: set[str] = set()

    for vehicle in candidates:
        full_specs, full_evaluations = _vehicle_pool_plan_inputs(vehicle, unavailable_batch_ids=set())
        free_specs, free_evaluations = _vehicle_pool_plan_inputs(vehicle, unavailable_batch_ids=reserved_batch_ids)
        if not full_specs:
            continue

        free_plan = build_bay_first_plate_plan(free_specs, free_evaluations, {})
        free_pool_plans = free_plan.get("pool_plans") or {}
        allocation_rows: List[Dict[str, Any]] = []
        blocked_batches: List[Dict[str, Any]] = []
        total_shortfall = 0.0

        for pool_key, spec in full_specs.items():
            demand = max(0.0, float(spec.get("required_qty_known") or 0.0))
            full_fg_batches = _usable_finished_batches(full_evaluations.get(pool_key) or {})
            free_fg_batches = _usable_finished_batches(free_evaluations.get(pool_key) or {})
            pool_plan = free_pool_plans.get(pool_key) or {}
            selected_batches = list(pool_plan.get("selected_batches") or [])
            selected_qty = sum(max(0.0, float(item.get("qty") or 0.0)) for item in selected_batches)
            shortfall = max(0.0, float(pool_plan.get("remaining_shortfall") or max(0.0, demand - selected_qty)))
            total_shortfall += shortfall

            blockers_for_pool = [
                dict(info) for info in reservation_owner_by_batch.values()
                if str(info.get("pool_key") or "") == pool_key
            ]
            if shortfall > WEIGHT_TOLERANCE_TONS:
                blocked_batches.extend(blockers_for_pool)

            allocation_rows.append({
                "pool_key": pool_key,
                "pool_available_fg": _round_tons(sum(float(b.get("qty") or 0.0) for b in full_fg_batches)),
                "vehicle_demand": _round_tons(demand),
                "free_before_vehicle": _round_tons(sum(float(b.get("qty") or 0.0) for b in free_fg_batches)),
                "allocated_fg": _round_tons(selected_qty),
                "reserved_batch_count": len(selected_batches),
                "allocation_shortfall": _round_tons(shortfall),
                "earlier_reserved_weight": _round_tons(sum(float(b.get("qty") or 0.0) for b in blockers_for_pool)),
                "earlier_reserved_batch_count": len(blockers_for_pool),
            })

        # Show the shared check only where another otherwise-ready truck references the
        # same pool, or where earlier reservations actually affect this truck.
        vehicle["shared_pool_allocations"] = [
            row for row in allocation_rows
            if pool_request_count.get(str(row.get("pool_key") or ""), 0) > 1
            or float(row.get("earlier_reserved_weight") or 0.0) > WEIGHT_TOLERANCE_TONS
        ]

        if total_shortfall <= WEIGHT_TOLERANCE_TONS:
            _apply_reserved_plate_plan(vehicle, free_plan)
            own_reservations: List[Dict[str, Any]] = []
            for item in vehicle.get("plate_plan") or []:
                batch_id = str(item.get("batch_id") or "")
                if not batch_id or batch_id in reserved_batch_ids:
                    continue
                info = {
                    "pool_key": item.get("pool_key"),
                    "batch_id": batch_id,
                    "batch": item.get("batch") or item.get("pk_mat_batch") or "",
                    "pk_mat_batch": item.get("pk_mat_batch") or "",
                    "qty": _round_tons(item.get("qty") or 0.0),
                    "current_bin": item.get("current_bin") or "",
                    "so_no": item.get("so_no") or "",
                    "so_item": item.get("so_item") or "",
                    "vehicle_key": vehicle.get("vehicle_key"),
                    "vehicle_no": vehicle.get("vehicle_no"),
                    "gate_entry_no": vehicle.get("gate_entry_no"),
                    "priority_stage": vehicle.get("source_vehicle_status_label") or _status_label(vehicle.get("source_vehicle_status")),
                    "priority_time": vehicle.get("tare_datetime") if vehicle.get("source_vehicle_status") == "T" else vehicle.get("gate_entry_datetime"),
                }
                reserved_batch_ids.add(batch_id)
                reservation_owner_by_batch[batch_id] = info
                own_reservations.append(info)
            vehicle["batch_reservation_status"] = "BATCHES_RESERVED"
            vehicle["reserved_batches"] = own_reservations
            vehicle["reserved_batch_count"] = len(own_reservations)
            vehicle["shared_blocking_batches"] = []
            vehicle["shared_blocking_vehicles"] = []
            vehicle["shared_blocking_batch_count"] = 0
            vehicle.setdefault("validation", {})["shared_fg_pool_contention"] = False
            continue

        # The vehicle was materially ready before higher-priority Batch IDs were reserved,
        # so any remaining shortfall here is a real sequencing conflict, not missing stock.
        contention_vehicles.add(str(vehicle.get("vehicle_key") or ""))
        vehicle.setdefault("validation", {})["shared_fg_pool_contention"] = True
        vehicle["shared_pool_shortfall"] = _round_tons(total_shortfall)
        vehicle["batch_reservation_status"] = "WAITING_FOR_EARLIER_TRUCK"

        unique_blockers: Dict[str, Dict[str, Any]] = {}
        for info in blocked_batches:
            batch_id = str(info.get("batch_id") or "")
            if batch_id:
                unique_blockers[batch_id] = info
        blocker_list = sorted(
            unique_blockers.values(),
            key=lambda item: (
                _sort_time(item.get("priority_time")),
                str(item.get("vehicle_no") or ""),
                str(item.get("current_bin") or ""),
                str(item.get("batch") or ""),
            ),
        )
        vehicle["shared_blocking_batches"] = blocker_list
        vehicle["shared_blocking_batch_count"] = len(blocker_list)

        blocker_vehicle_map: Dict[str, Dict[str, Any]] = {}
        for info in blocker_list:
            blocker_key = str(info.get("vehicle_key") or info.get("vehicle_no") or "EARLIER")
            entry = blocker_vehicle_map.setdefault(blocker_key, {
                "vehicle_key": info.get("vehicle_key"),
                "vehicle_no": info.get("vehicle_no"),
                "gate_entry_no": info.get("gate_entry_no"),
                "reserved_weight": 0.0,
                "batch_count": 0,
                "priority_stage": info.get("priority_stage"),
                "priority_time": info.get("priority_time"),
            })
            entry["reserved_weight"] += float(info.get("qty") or 0.0)
            entry["batch_count"] += 1
        vehicle["shared_blocking_vehicles"] = [
            {**entry, "reserved_weight": _round_tons(entry.get("reserved_weight") or 0.0)}
            for entry in blocker_vehicle_map.values()
        ]

        assignable_for_need = sum(
            min(float(row.get("vehicle_demand") or 0.0), float(row.get("allocated_fg") or 0.0))
            for row in allocation_rows
        )
        blocker_names = ", ".join(
            str(item.get("vehicle_no") or "earlier truck")
            for item in vehicle.get("shared_blocking_vehicles") or []
        ) or "an earlier truck"

        vehicle["derived_action_state"] = "HOLD_FOR_SHARED_MATERIAL"
        vehicle["ready"] = False
        vehicle["decision_summary"] = "WAIT - PLATES GIVEN TO EARLIER TRUCK"
        vehicle["truck_action"] = "WAIT. Do not send this truck to loading yet."
        vehicle["finishing_action"] = "Do not take the listed Batch IDs for this truck. They are kept for the earlier truck."
        _clear_tentative_plan_for_shared_wait(vehicle)
        vehicle.setdefault("decision_reasons", []).insert(0, _reason(
            "SHARED_FG_POOL_CONTENTION",
            "Earlier truck has some of the same plates",
            (
                f"Ready plates are in the yard, but {blocker_names} already has first use of some of the same Batch IDs. "
                f"This truck needs {_round_tons(vehicle.get('overall_required_qty') or 0.0):.2f} T. "
                f"Only {_round_tons(assignable_for_need):.2f} T can be assigned now after the earlier Batch IDs are kept aside."
            ),
            "Wait. Do not send this truck. After the earlier truck loads or leaves, refresh the screen.",
            "CRITICAL" if vehicle.get("source_vehicle_status") == "T" else "WARNING",
        ))

    return {
        "shared_material_pools": sum(1 for count in pool_request_count.values() if count > 1),
        "shared_pool_contention_vehicles": len(contention_vehicles),
        "reserved_physical_batches": len(reserved_batch_ids),
    }


# -----------------------------------------------------------------------------
# Dispatch Created-DO integration (Hybrid / Option B).  READ-ONLY.
#
# DISPATCH DECIDES WHAT TO LOAD; Vehicle Sequencing decides WHEN and WHERE the
# vehicle proceeds using Dispatch's approved plan.  All matching/reading lives in
# vehicle_dispatch_link.py; this block only overlays the result on vehicles that
# build_real_vehicles() has already built.  Unlinked vehicles are untouched.
# -----------------------------------------------------------------------------

DO_ISSUE_LABELS = {
    "SO_ITEM_MISMATCH": "SO / Item Mismatch",
    "VEHICLE_MISMATCH": "Vehicle Number Mismatch",
    "DO_TIMING": "DO Match Review",
}
DO_VALIDATION_LABELS = {
    "READY": "DO Material Ready",
    "MATERIAL_HOLD": "DO Material On Hold (WIP)",
    "MATERIAL_REVIEW": "DO Material Mismatch",
    "PLAN_REDUCED": "Reserved Batch Released",
    "ALL_RELEASED": "Reserved Batch Released",
    "LP_REVIEW": "DO Loading Point Check",
    "AFTER_LOADING": "Loading stage passed",
    "NOT_EVALUATED": "Not evaluated",
}
# Independent (Gate-pool based) material findings become diagnostics once a valid DO
# is the authority for the batches.  Journey-integrity reasons are always kept.
_DO_INDEPENDENT_REASON_CODES = {
    "FG_NOT_READY", "MATERIAL_STATUS_UNKNOWN", "STORAGE_BIN_DATA_QUALITY", "LOADING_ROUTE_DATA_REQUIRED",
    "SAP_MATERIAL_NOT_FOUND", "GATE_SAP_JOIN_MISSING", "GATE_SO_ITEM_AMBIGUOUS", "GATE_DELIVERY_DATA_MISSING",
    "REQUIRED_QTY_MISSING",
}
_DO_LOAD_ENV = _truthy(os.getenv("VEHICLE_DO_RESERVES_BATCHES", "1"))


def _do_parse_gate_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except Exception:
        return None
    return dt.replace(tzinfo=IST_TZ) if dt.tzinfo is None else dt


def _do_journey_inputs(vehicles: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    journeys: List[Dict[str, Any]] = []
    for vehicle in vehicles:
        pairs: set = set()
        complete = True
        for line in vehicle.get("deliveries") or []:
            so = dolink.cmp_so_no(line.get("so_no"))
            if not so:
                continue
            item = dolink.cmp_so_item(line.get("so_item"), line.get("so_no"))
            pairs.add((so, item))
            if not item:
                complete = False
        journeys.append({
            "vehicle_key": str(vehicle.get("vehicle_key") or ""),
            "vehicle_no": vehicle.get("vehicle_no"),
            "vehicle_norm": dolink.normalize_vehicle_number(vehicle.get("vehicle_no")),
            "status": vehicle.get("source_vehicle_status"),
            "gate_dt": _do_parse_gate_dt(vehicle.get("gate_entry_datetime")),
            "gate_pairs": pairs, "gate_sos": {so for so, _ in pairs},
            "gate_pairs_complete": bool(pairs) and complete,
        })
    return journeys


def _do_label(status: str, issue: str, record_id: str = "") -> str:
    if status == dolink.LINKED:
        return f"DO Linked — {record_id}" if record_id else "DO Linked"
    if status == dolink.NOT_FOUND:
        return "DO Not Found — Check"
    if status == dolink.MULTIPLE:
        return "Multiple DOs — Verify"
    if status == dolink.RESTORED:
        return "DO Restored"
    if status == dolink.UNAVAILABLE:
        return "DO Data Unavailable — Unverified"
    return DO_ISSUE_LABELS.get(issue, "DO Match Review")


def _do_default_fields(vehicle: Dict[str, Any], status: str, issue: str = "", detail: str = "") -> None:
    vehicle.update({
        "do_link_status": status, "do_link_issue": issue, "do_link_label": _do_label(status, issue),
        "do_link_detail": detail, "do_match_basis": [], "do_candidates": [], "do_plan_authoritative": False,
        "created_do_id": "", "created_do_key": "", "do_validation_status": "NOT_EVALUATED",
        "do_validation_label": DO_VALIDATION_LABELS["NOT_EVALUATED"], "do_validation_detail": "",
        "do_active_batch_count": 0, "do_released_batch_count": 0, "do_original_batch_count": 0,
        "do_batches": [], "do_signature": "",
    })


def _do_descriptive_fields(rec: Dict[str, Any]) -> Dict[str, Any]:
    items = rec["items"]
    return {
        "created_do_id": rec["display_do_id"], "created_do_key": rec["do_key"],
        "do_vehicle_number": rec["vehicle_number"],
        "do_loading_date": rec["loading_date"].isoformat() if rec["loading_date"] else "",
        "do_created_at": rec["created_at_iso"], "do_assigned_loading_point": rec["assigned_lp"] or None,
        "do_target_bin": rec["target_bin"] or None, "do_planned_weight_t": rec["planned_weight_t"],
        "do_original_batch_count": len(items),
        "do_released_batch_count": sum(1 for i in items if i["released"]),
        "do_active_batch_count": sum(1 for i in items if not i["released"]),
        "do_so_numbers": rec["so_numbers"], "do_so_items": rec["so_items"],
        "do_customers": rec["customers"], "do_ship_cities": rec["ship_cities"],
        "do_priority_label": rec["priority_label"], "do_priority_reason": rec["priority_reason"],
        "do_consolidation_required": rec["consolidation_required"],
        "do_finishing_moves": rec["finishing_moves"], "do_source_bins": rec["source_bins"],
        "do_loading_point_reason": rec["loading_point_reason"],
    }


def _do_batch_readiness(item: Dict[str, Any], res: Dict[str, Any]) -> Tuple[str, str]:
    row = res.get("row") or {}
    match = res["match"]
    if match == "MISSING":
        return "MISSING", "Batch was not found in the live material sheet."
    if match == "AMBIGUOUS":
        return "AMBIGUOUS", f"{res.get('candidate_count')} live rows fit this batch; the exact plate cannot be identified."
    if match == "CHANGED":
        return "CHANGED", f"Live weight {float(row.get('qty') or 0):.3f} T differs from the approved {item['weight']:.3f} T."
    excluded, _category, label = is_excluded_for_vehicle_loading(row.get("pk_mat_batch"), row.get("material_number"))
    if excluded:
        return "EXCLUDED", label or "Special material is excluded from vehicle loading."
    if _clean(row.get("mvt")) in {"601", "641"}:
        return "DISPATCHED", "Movement type 601/641: this material has already been issued."
    classification = row.get("classification") or _vehicle_material_classification(row.get("status"))
    if classification == "FG":
        return "READY", ""
    if classification == "WIP":
        return "WIP", "Live Status is WIP."
    return "UNKNOWN", "Live Status is not FG or WIP."


def _do_batch_entries(rec: Dict[str, Any], index: Optional[Dict[str, List[Dict[str, Any]]]]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for item in rec["items"]:
        entry: Dict[str, Any] = {
            "material_identity": item["ident"], "batch": item["batch"], "pk_mat_batch": item["pk_mat_batch"],
            "so_no": item["so_no"], "so_item": item["so_item"], "planned_weight_t": item["weight"],
            "original_bin": item["original_bin"], "target_bin": rec["target_bin"],
            "loading_point": rec["assigned_lp"], "customer": item["customer"], "ship_city": item["ship_city"],
            "reservation_state": "RELEASED" if item["released"] else "ACTIVE",
            "released_at": item["released_at"], "released_by": item["released_by"], "release_reason": item["release_reason"],
            "handling_action": item["handling_action"], "handling_instruction": item["handling_instruction"],
            "match": "NOT_EVALUATED", "readiness": "NOT_EVALUATED", "issue": "", "current_bin": "",
            "live_qty": None, "live_status": "", "classification": "", "moved": False, "live_batch_id": "",
        }
        if index is not None and not item["released"]:
            res = dolink.resolve_item(item, index)
            readiness, issue = _do_batch_readiness(item, res)
            row = res.get("row") or {}
            entry.update({
                "match": res["match"], "readiness": readiness, "issue": issue,
                "current_bin": row.get("batch_storage_bin") or "", "live_qty": _round_tons(row.get("qty")) if row else None,
                "live_status": row.get("status") or "", "classification": row.get("classification") or "",
                "moved": bool(row) and dolink.cmp_bin(row.get("batch_storage_bin")) != dolink.cmp_bin(item["original_bin"]),
                "live_batch_id": _batch_identity(row) if row else "", "_row": row,
            })
        entries.append(entry)
    return entries


def _do_validate(vehicle: Dict[str, Any], rec: Dict[str, Any], entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    stage = vehicle.get("source_vehicle_status")
    severity = "CRITICAL" if stage == "T" else "WARNING"
    active = [e for e in entries if e["reservation_state"] == "ACTIVE"]
    released = [e for e in entries if e["reservation_state"] == "RELEASED"]
    review_set = {"MISSING", "AMBIGUOUS", "CHANGED", "EXCLUDED", "DISPATCHED", "UNKNOWN"}
    review = [e for e in active if e["readiness"] in review_set]
    wip = [e for e in active if e["readiness"] == "WIP"]
    lp = _clean_code(rec["assigned_lp"])
    lp_valid = lp in LP_BY_ID
    did = rec["display_do_id"]

    def names(items: List[Dict[str, Any]]) -> str:
        shown = ", ".join(f"{e['batch'] or '—'} ({e['so_no']}/{e['so_item']})" for e in items[:6])
        return shown + (f" + {len(items) - 6} more" if len(items) > 6 else "")

    reasons: List[Dict[str, str]] = []
    if not active:
        status = "ALL_RELEASED"
        reasons.append(_reason("DO_ALL_RELEASED", "Every reserved batch of this DO was released",
                               f"All {len(entries)} batch(es) of {did} were released in Dispatch. No approved material remains.",
                               "Supervisor: confirm with Dispatch before loading. No replacement material is selected automatically.", severity))
    elif review:
        status = "MATERIAL_REVIEW"
        by_code: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for e in review:
            by_code[e["readiness"]].append(e)
        for code, group in by_code.items():
            reasons.append(_reason(f"DO_BATCH_{code}", f"Approved batch problem: {code.replace('_', ' ').title()}",
                                   f"{did}: {names(group)} — {group[0]['issue']}",
                                   "Supervisor / Dispatch must resolve this exact batch. No substitute batch is chosen.", severity))
    elif released:
        status = "PLAN_REDUCED"
    elif not lp_valid:
        status = "LP_REVIEW"
    elif wip:
        status = "MATERIAL_HOLD"
    else:
        status = "READY"
    if released:
        reasons.append(_reason("DO_BATCH_RELEASED", "Reserved batch released from the DO",
                               f"{len(released)} of {len(entries)} batch(es) of {did} were released ({names(released)}). "
                               f"Active load is {len(active)} batch(es) / {sum(e['planned_weight_t'] for e in active):.3f} T "
                               f"against the originally approved {rec['planned_weight_t']:.3f} T.",
                               "Confirm the reduced load with Dispatch. No replacement material is added automatically.", severity))
    if status != "ALL_RELEASED" and not lp_valid:
        reasons.append(_reason("DO_LP_INVALID", "Approved loading point is missing or not recognised",
                               f"{did} has loading point '{rec['assigned_lp'] or '—'}', which is not a known loading point.",
                               "Confirm the loading point with Dispatch. A different LP is not assigned automatically.", severity))
    if wip:
        reasons.append(_reason("DO_BATCH_WIP", "Approved batch is still WIP",
                               f"{did}: {names(wip)} — live Status is WIP.",
                               "Keep the truck waiting. Finish exactly these batches; no other batch replaces them.", severity))
    return {
        "status": status, "reasons": reasons, "active": active, "released": released, "wip": wip, "review": review,
        "lp": lp if lp_valid else "", "lp_valid": lp_valid,
    }


def _do_plate_plan(rec: Dict[str, Any], active: List[Dict[str, Any]], lp: str) -> List[Dict[str, Any]]:
    bay = _loading_bay(lp)
    plan: List[Dict[str, Any]] = []
    for e in active:
        row = e.get("_row") or {}
        current_bin = _clean_code(e["current_bin"] or e["original_bin"])
        qty = e["live_qty"] if e["live_qty"] is not None else e["planned_weight_t"]
        plan.append({
            "pool_key": f"SO_ITEM|{dolink.cmp_so_no(e['so_no'])}|{dolink.cmp_so_item(e['so_item'], e['so_no'])}",
            "so_no": e["so_no"], "so_item": e["so_item"], "batch_id": e["live_batch_id"],
            "batch": e["batch"], "pk_mat_batch": e["pk_mat_batch"] or row.get("pk_mat_batch") or "",
            "material_number": row.get("material_number") or "", "qty": _round_tons(qty),
            "current_bin": current_bin, "original_bin": e["original_bin"], "source_loading_point": None,
            "source_bay": "", "target_bay": bay, "target_loading_point": lp,
            "target_staging_bin": "", "target_bin": rec["target_bin"], "move_required": False,
            "pre_shift_required": False, "handling_mode": "DO_APPROVED_PLAN",
            "storage_bin_data_warning": False, "do_readiness": e["readiness"], "do_match": e["match"],
            "action": e["handling_instruction"] or f"Batch {e['batch']}: load from {current_bin or 'its current bin'} at {lp or 'the approved loading point'} (Dispatch-approved).",
        })
    return plan


def _do_apply_to_vehicle(vehicle: Dict[str, Any], rec: Dict[str, Any], index: Optional[Dict[str, List[Dict[str, Any]]]]) -> Dict[str, Any]:
    """Apply the approved DO load to a journey (mutates ``vehicle``; caller supplies a copy)."""
    stage = vehicle.get("source_vehicle_status")
    vehicle.update(_do_descriptive_fields(rec))
    entries = _do_batch_entries(rec, index if stage in {"I", "T"} else None)
    if stage not in {"I", "T"}:
        # Past loading: keep the journey exactly as is; only show the approved list.
        vehicle["do_validation_status"] = "AFTER_LOADING"
        vehicle["do_validation_label"] = DO_VALIDATION_LABELS["AFTER_LOADING"]
        vehicle["do_validation_detail"] = "Loading stage has passed; the journey continues through PGI / Gate Out unchanged."
        vehicle["do_batches"] = [{k: v for k, v in e.items() if k != "_row"} for e in entries]
        return {"seed": {}}

    verdict = _do_validate(vehicle, rec, entries)
    active, lp = verdict["active"], verdict["lp"]
    finishing = dolink.finishing_verification(rec, active)
    status = verdict["status"]
    plan = _do_plate_plan(rec, active, lp)
    total_qty = _round_tons(sum(float(p["qty"] or 0) for p in plan))
    bay = _loading_bay(lp)

    independent = {
        "state": vehicle.get("derived_action_state"), "recommended_loading_point": vehicle.get("recommended_loading_point"),
        "selected_loading_points": list(vehicle.get("selected_loading_points") or []),
        "batches": [(p.get("batch"), p.get("current_bin")) for p in (vehicle.get("plate_plan") or [])],
        "note": "Diagnostic only. The Dispatch-approved plan below is what the truck follows.",
    }
    independent["loading_point_differs"] = bool(lp and independent["recommended_loading_point"] and independent["recommended_loading_point"] != lp)
    vehicle["independent_sequencing"] = independent

    journey_blocked = bool((vehicle.get("validation") or {}).get("status_inconsistent")
                           or (vehicle.get("validation") or {}).get("missing_identity")
                           or (vehicle.get("validation") or {}).get("del_qty_zero"))
    reasons = list(verdict["reasons"])
    required, complete = vehicle.get("overall_required_qty"), vehicle.get("overall_required_qty_complete")
    active_weight = _round_tons(sum(e["planned_weight_t"] for e in active))
    if complete and required is not None and abs(float(required) - active_weight) > max(1.0, WEIGHT_TOLERANCE_TONS):
        reasons.append(_reason("DO_QTY_DIFFERS", "Gate delivery quantity differs from the DO",
                               f"Gate shows {float(required):.2f} T; the active DO load is {active_weight:.2f} T (approved {rec['planned_weight_t']:.2f} T).",
                               "Informational. Confirm with Dispatch if the difference is not expected.", "INFO"))
    if status == "READY":
        reasons.append(_reason("DO_APPROVED_LOAD", f"Dispatch-approved load {rec['display_do_id']}",
                               f"{len(active)} approved batch(es) / {active_weight:.3f} T are all live FG. Loading point {lp}, target bin {rec['target_bin'] or '—'}.",
                               f"Send to {lp} and load only the approved Batch IDs.", "INFO"))

    kept, moved_out = [], []
    for r in vehicle.get("decision_reasons") or []:
        (moved_out if r.get("code") in _DO_INDEPENDENT_REASON_CODES else kept).append(r)
    vehicle["independent_sequencing_notes"] = moved_out
    vehicle["decision_reasons"] = reasons + kept

    route_text = lp or "the approved loading point"
    moves_active = [m for m in rec["finishing_moves"] if any(
        e["batch"] == m["batch"] and dolink.cmp_so_no(e["so_no"]) == dolink.cmp_so_no(m["so_no"]) for e in active)]
    if rec["consolidation_required"] and moves_active:
        finishing_text = (f"Dispatch finishing plan: consolidate into {rec['target_bin']}. {finishing['detail']} "
                          + " ".join(m["instruction"] for m in moves_active[:6] if m["instruction"]))
    else:
        finishing_text = f"Dispatch plan: one-bin load in {rec['target_bin'] or 'the target bin'}. {finishing['detail']}"
    vehicle.update({
        "do_plan_authoritative": True, "do_validation_status": status,
        "do_validation_label": DO_VALIDATION_LABELS.get(status, status),
        "do_validation_detail": (reasons[0]["detail"] if reasons else ""),
        "do_active_weight_t": active_weight, "do_finishing_status": finishing["status"],
        "do_finishing_detail": finishing["detail"], "do_finishing_counts": {k: finishing[k] for k in ("total", "at_target", "pending", "unknown")},
        "do_batches": [{k: v for k, v in e.items() if k != "_row"} for e in entries],
        "do_lp_differs_from_independent": independent["loading_point_differs"],
        "recommended_loading_point": lp or None, "selected_loading_points": [lp] if lp else [], "secondary_loading_points": [],
        "split_loading_required": False, "primary_loading_bay": bay, "selected_bays": [bay] if bay else [],
        "truck_stop_count": 1 if lp else 0,
        "bay_loading_plan": [{
            "stop_no": 1, "bay": bay, "loading_point": lp, "target_staging_bin": rec["target_bin"] or "",
            "planned_qty": total_qty, "move_qty": 0.0, "batch_count": len(plan), "move_count": 0,
            "pre_shift_count": 0, "pre_shift_weight": 0.0, "direct_crane_count": len(plan),
            "direct_crane_weight": total_qty, "current_bins": sorted({p["current_bin"] for p in plan if p["current_bin"]}),
        }] if lp else [],
        "target_staging_bins": {}, "plate_plan": plan, "plate_plan_count": len(plan), "plate_plan_total_qty": total_qty,
        "plate_move_count": 0, "plate_move_weight": 0.0, "pre_shift_count": 0, "pre_shift_weight": 0.0,
        "direct_crane_batch_count": len(plan), "direct_crane_weight": total_qty,
        "handling_mode": "DO_APPROVED_PLAN",
        "truck_action": f"Send truck to {route_text}. Load ONLY the Batch IDs approved in {rec['display_do_id']}.",
        "finishing_action": finishing_text.strip(),
        "routing_confidence": "CONFIRMED" if lp else "UNAVAILABLE",
        "batch_reservation_status": "DO_APPROVED_BATCHES",
        "reserved_batch_count": len(plan),
        "ready": bool(status == "READY" and not journey_blocked),
    })
    vehicle["reserved_batches"] = [{
        "pool_key": p["pool_key"], "batch_id": p["batch_id"], "batch": p["batch"], "pk_mat_batch": p["pk_mat_batch"],
        "qty": p["qty"], "current_bin": p["current_bin"], "so_no": p["so_no"], "so_item": p["so_item"],
        "vehicle_key": vehicle.get("vehicle_key"), "vehicle_no": vehicle.get("vehicle_no"),
        "gate_entry_no": vehicle.get("gate_entry_no"), "priority_stage": vehicle.get("source_vehicle_status_label"),
        "priority_time": vehicle.get("tare_datetime") if stage == "T" else vehicle.get("gate_entry_datetime"),
    } for p in plan if p["batch_id"]]

    for line in vehicle.get("deliveries") or []:
        so, item = dolink.cmp_so_no(line.get("so_no")), dolink.cmp_so_item(line.get("so_item"), line.get("so_no"))
        mine = [p for p in plan if dolink.cmp_so_no(p["so_no"]) == so and (not item or dolink.cmp_so_item(p["so_item"], p["so_no"]) == item)]
        line["selected_plate_plan"] = mine
        line["selected_plate_qty"] = _round_tons(sum(float(p["qty"] or 0) for p in mine))
        if mine:
            line["recommended_loading_point"] = lp or None
            line["selected_loading_points"] = [lp] if lp else []
            line["secondary_loading_points"] = []
            line["selected_bays"] = [bay] if bay else []
            line["split_loading_required"] = False
            line["routing_available"] = bool(lp)
            line["routing_confidence"] = "CONFIRMED" if lp else "UNAVAILABLE"
    vehicle.setdefault("validation", {})["do_plan_authoritative"] = True

    if not journey_blocked:
        if status == "READY":
            vehicle["derived_action_state"] = "SEND_TO_LOADING_POINT" if stage == "T" else "PLAN_LOADING_POINT"
            vehicle["decision_summary"] = (f"SEND TO {lp}" if stage == "T" else f"KEEP READY FOR {lp}")
        elif status == "MATERIAL_HOLD":
            vehicle["derived_action_state"] = "URGENT_HOLD_FOR_FINISHING" if stage == "T" else "HOLD_FOR_FINISHING"
            vehicle["decision_summary"] = "WAIT - APPROVED PLATES NOT READY"
            vehicle["do_hold_alert"] = True
        else:
            vehicle["derived_action_state"] = "REVIEW_REQUIRED"
            vehicle["decision_summary"] = f"CHECK DATA - {DO_VALIDATION_LABELS.get(status, status).upper()}"
    vehicle["do_signature"] = hashlib.sha1(json.dumps(
        [rec["do_key"], status, [(e["material_identity"], e["reservation_state"], e["readiness"], e["current_bin"], e["live_qty"]) for e in entries]],
        default=str, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]

    seed: Dict[str, Dict[str, Any]] = {}
    if _DO_LOAD_ENV:
        for info in vehicle["reserved_batches"]:
            seed[str(info["batch_id"])] = dict(info)
    return {"seed": seed}


def apply_created_do_links(
    vehicles: List[Dict[str, Any]],
    do_data: Optional[Dict[str, Any]],
    material_rows: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Overlay Dispatch Created-DO links on built vehicles.  Never raises; never writes.

    Returns ``{"integration", "awaiting", "seed"}``.  On any failure vehicles keep their
    existing independent plan and are labelled as unverified rather than 'no DO'.
    """
    out: Dict[str, Any] = {"integration": {"state": "DISABLED", "version": None}, "awaiting": [], "seed": {}}
    if dolink is None or do_data is None:
        for vehicle in vehicles:
            _do_default_fields(vehicle, dolink.UNAVAILABLE if dolink else "UNAVAILABLE", "", "Created DO integration is not loaded.")
        return out
    base = {"version": dolink.LINK_VERSION, "lookback_days": do_data.get("lookback_days"), "elapsed_ms": do_data.get("elapsed_ms"),
            "records_in_window": do_data.get("row_count")}
    if not do_data.get("ok"):
        for vehicle in vehicles:
            _do_default_fields(vehicle, dolink.UNAVAILABLE, "DO_UNAVAILABLE",
                               "Dispatch Created DO data could not be read. The DO status of this truck is unverified; normal sequencing continues.")
        out["integration"] = {**base, "state": "UNAVAILABLE", "error": do_data.get("error") or "Created DO data unavailable"}
        return out

    try:
        now = _now_utc()
        matched = dolink.match_journeys(_do_journey_inputs(vehicles), do_data.get("records") or [], now)
    except Exception as exc:
        LOG.exception("Vehicle Sequencing: Created DO matching failed: %s", exc)
        for vehicle in vehicles:
            _do_default_fields(vehicle, dolink.UNAVAILABLE, "DO_UNAVAILABLE", "Created DO matching failed; DO status is unverified.")
        out["integration"] = {**base, "state": "UNAVAILABLE", "error": "Created DO matching failed"}
        return out

    index: Optional[Dict[str, List[Dict[str, Any]]]] = None
    seed: Dict[str, Dict[str, Any]] = {}
    errors = 0
    for vehicle in vehicles:
        link = matched["by_vehicle"].get(str(vehicle.get("vehicle_key") or "")) or {
            "status": dolink.NOT_FOUND, "issue": "DO_NOT_FOUND", "detail": "No active Created DO matches this vehicle and Gate Entry.",
            "record": None, "basis": [], "candidates": [],
        }
        work = copy.deepcopy(vehicle)
        try:
            _do_default_fields(work, link["status"], link.get("issue") or "", link.get("detail") or "")
            work["do_match_basis"] = list(link.get("basis") or [])
            work["do_candidates"] = list(link.get("candidates") or [])
            stage = work.get("source_vehicle_status")
            rec = link.get("record")
            if link["status"] == dolink.LINKED and rec is not None:
                work["do_link_label"] = _do_label(dolink.LINKED, "", rec["display_do_id"])
                if stage in {"I", "T"} and index is None:
                    index = dolink.build_material_index(material_rows)
                result = _do_apply_to_vehicle(work, rec, index)
                seed.update(result["seed"])
            elif link["status"] == dolink.RESTORED and stage == "T":
                # Truck may already be loading: do not silently switch or erase anything.
                work["derived_action_state"] = "REVIEW_REQUIRED"
                work["decision_summary"] = "CHECK DATA - DO RESTORED"
                work.setdefault("decision_reasons", []).insert(0, _reason(
                    "DO_RESTORED", "Created DO was restored in Dispatch", link.get("detail") or "",
                    "Supervisor review required before loading continues. The journey is preserved.", "CRITICAL"))
            elif link["status"] in {dolink.REVIEW, dolink.MULTIPLE} and stage in {"I", "T"}:
                work.setdefault("decision_reasons", []).insert(0, _reason(
                    f"DO_{link.get('issue') or 'MATCH_REVIEW'}", _do_label(link["status"], link.get("issue") or ""),
                    link.get("detail") or "", "Verify with Dispatch. Existing sequencing continues; no DO was attached.",
                    "WARNING"))
            vehicle.clear()
            vehicle.update(work)
        except Exception as exc:  # one vehicle's problem must not affect the others
            errors += 1
            LOG.exception("Vehicle Sequencing: DO overlay failed for %s: %s", vehicle.get("vehicle_key"), exc)
            _do_default_fields(vehicle, dolink.UNAVAILABLE, "DO_UNAVAILABLE", "DO overlay failed for this truck; DO status is unverified.")

    awaiting: List[Dict[str, Any]] = []
    for entry in matched["awaiting"]:
        rec, review = entry["record"], entry.get("review") or {}
        awaiting.append({
            "created_do_id": rec["display_do_id"], "created_do_key": rec["do_key"],
            "vehicle_number": rec["vehicle_number"], "loading_date": rec["loading_date"].isoformat() if rec["loading_date"] else "",
            "created_at": rec["created_at_iso"], "so_numbers": rec["so_numbers"], "so_items": rec["so_items"],
            "customers": rec["customers"], "ship_cities": rec["ship_cities"], "planned_weight_t": rec["planned_weight_t"],
            "assigned_loading_point": rec["assigned_lp"] or None, "target_bin": rec["target_bin"] or None,
            "active_batch_count": sum(1 for i in rec["items"] if not i["released"]),
            "original_batch_count": len(rec["items"]), "released_batch_count": sum(1 for i in rec["items"] if i["released"]),
            "priority_label": rec["priority_label"], "status": "Awaiting Gate Entry", "status_code": "AWAITING_GATE_ENTRY",
            "review_note": review.get("note") or "", "related_vehicle_key": review.get("vehicle_key") or "",
        })
    out.update({"awaiting": awaiting, "seed": seed})
    out["integration"] = {**base, "state": "OK" if not errors else "PARTIAL", "stats": matched["stats"], "vehicle_errors": errors}
    return out


# -----------------------------------------------------------------------------
# Durable history / alert store
# -----------------------------------------------------------------------------
class VehicleSequencingStore:
    # SQLite messages that mean "another connection currently owns the writer lock".
    # Only these are retried; every other OperationalError (no such table/column,
    # syntax errors, ...) is a genuine defect and must surface immediately.
    _SQLITE_BUSY_MARKERS = (
        "database is locked",
        "database table is locked",
        "database schema is locked",
        "database is busy",
    )

    def __init__(self, engine: Any):
        self.engine = engine
        self.enabled = engine is not None
        # Lock ordering (never reverse): _schema_lock -> _write_lock -> DB transaction.
        self._schema_lock = threading.Lock()
        self._write_lock = threading.RLock()
        self._schema_ready = False
        self._write_retries = self._env_int("VEHICLE_DB_WRITE_RETRIES", 6, minimum=0)
        self._retry_base_seconds = self._env_float("VEHICLE_DB_RETRY_BASE_SECONDS", 0.15, minimum=0.01)
        self._retry_max_seconds = max(
            self._retry_base_seconds,
            self._env_float("VEHICLE_DB_RETRY_MAX_SECONDS", 2.0, minimum=0.01),
        )
        self._write_metrics: Dict[str, int] = {"sqlite_lock_retries": 0, "sqlite_lock_failures": 0}
        if self.enabled:
            try:
                self.ensure_schema()
            except Exception as exc:
                # Persistence must never prevent the live Gate/SAP control tower from
                # registering.  Keep the store enabled so a later request can retry
                # schema setup after a transient SQLite lock/error.
                LOG.exception("Vehicle Sequencing persistence schema initialisation deferred: %s", exc)

    # ------------------------------------------------------------------
    # Controlled write path (Vehicle Sequencing persistence only)
    # ------------------------------------------------------------------
    @staticmethod
    def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
        try:
            return max(minimum, int(str(os.getenv(name, default)).strip()))
        except Exception:
            return max(minimum, default)

    @staticmethod
    def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
        try:
            return max(minimum, float(str(os.getenv(name, default)).strip()))
        except Exception:
            return max(minimum, default)

    @staticmethod
    def _is_sqlite_busy_error(exc: BaseException) -> bool:
        """True only for transient SQLite lock/busy contention."""
        parts: List[str] = []
        # SQLAlchemy appends "[SQL: ...] [parameters: ...]" to str(exc).  Strip it so
        # alert text/parameters can never be mistaken for a SQLite error message.
        parts.append(str(exc).split("[SQL:", 1)[0])
        orig = getattr(exc, "orig", None)
        if orig is not None:
            parts.append(str(orig))
        message = " ".join(parts).lower()
        return any(marker in message for marker in VehicleSequencingStore._SQLITE_BUSY_MARKERS)

    def write_metrics(self) -> Dict[str, int]:
        return dict(self._write_metrics)

    def _run_write(self, operation_name: str, operation: Callable[[], Any]) -> Any:
        """Run one complete DB write transaction with in-process serialisation and retry.

        ``operation`` must open its own ``engine.begin()`` transaction.  A failed attempt
        therefore commits/rolls back and releases its connection *before* this helper
        sleeps, and every retry starts a brand-new transaction.  Only SQLite lock/busy
        errors are retried, with bounded exponential backoff.
        """
        max_retries = self._write_retries
        with self._write_lock:
            attempt = 0
            while True:
                try:
                    return operation()
                except OperationalError as exc:
                    if not self._is_sqlite_busy_error(exc):
                        raise
                    if attempt >= max_retries:
                        self._write_metrics["sqlite_lock_failures"] += 1
                        LOG.warning(
                            "Vehicle Sequencing SQLite still busy during %s after %d retries; giving up",
                            operation_name, max_retries,
                        )
                        raise
                    attempt += 1
                    delay = min(self._retry_max_seconds, self._retry_base_seconds * (2 ** (attempt - 1)))
                    self._write_metrics["sqlite_lock_retries"] += 1
                    LOG.warning(
                        "Vehicle Sequencing SQLite busy during %s; retry %d/%d in %.2fs",
                        operation_name, attempt, max_retries, delay,
                    )
                # The failed transaction has fully exited here; sleep with no DB resources held.
                time.sleep(delay)

    def ensure_schema(self) -> None:
        if not self.enabled or self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            # Additive, idempotent DDL only.  _schema_ready is set only after it succeeds,
            # so a failure (including exhausted lock retries) lets a later call retry.
            self._run_write("ensure_schema", self._create_schema_once)
            self._schema_ready = True

    def _create_schema_once(self) -> None:
        with self.engine.begin() as con:
            con.execute(text("""
                CREATE TABLE IF NOT EXISTS vehicle_journey_history (
                    vehicle_key TEXT PRIMARY KEY,
                    gate_entry_no TEXT,
                    vehicle_no TEXT,
                    deliveries_json TEXT,
                    first_seen_i TEXT,
                    first_seen_t TEXT,
                    first_seen_w TEXT,
                    first_seen_g TEXT,
                    first_seen_o TEXT,
                    recommended_lp TEXT,
                    recommendation_time TEXT,
                    tare_time TEXT,
                    gross_time TEXT,
                    pgi_time TEXT,
                    gate_out_time TEXT,
                    tat_t_to_w_minutes REAL,
                    tat_w_to_g_minutes REAL,
                    tat_g_to_o_minutes REAL,
                    tat_t_to_o_minutes REAL,
                    last_source_status TEXT,
                    last_derived_state TEXT,
                    last_seen_at TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    last_payload_json TEXT
                )
            """))
            con.execute(text("""
                CREATE TABLE IF NOT EXISTS vehicle_status_transitions (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    vehicle_key TEXT NOT NULL,
                    gate_entry_no TEXT,
                    vehicle_no TEXT,
                    from_status TEXT,
                    to_status TEXT NOT NULL,
                    source_event_time TEXT,
                    detected_at TEXT NOT NULL,
                    UNIQUE(vehicle_key, to_status)
                )
            """))
            con.execute(text("""
                CREATE TABLE IF NOT EXISTS vehicle_recommendation_history (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    vehicle_key TEXT NOT NULL,
                    recommended_lp TEXT,
                    selected_lps_json TEXT,
                    distribution_json TEXT,
                    recommendation_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """))
            con.execute(text("""
                CREATE TABLE IF NOT EXISTS vehicle_alerts (
                    alert_id TEXT PRIMARY KEY,
                    alert_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    escalation_level TEXT,
                    vehicle_key TEXT NOT NULL,
                    vehicle_no TEXT,
                    gate_entry_no TEXT,
                    delivery_no TEXT,
                    so_no TEXT,
                    so_item TEXT,
                    vehicle_status TEXT,
                    derived_action_state TEXT,
                    loading_point TEXT,
                    message TEXT,
                    target_team TEXT,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    resolved_at TEXT,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    acknowledged_by TEXT,
                    acknowledged_at TEXT,
                    email_sent_at TEXT,
                    email_state_json TEXT,
                    repeat_count INTEGER NOT NULL DEFAULT 0,
                    details_json TEXT
                )
            """))
            con.execute(text("""
                CREATE TABLE IF NOT EXISTS vehicle_alert_ack_history (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    alert_id TEXT NOT NULL,
                    acknowledged_by TEXT,
                    acknowledged_at TEXT NOT NULL
                )
            """))
            con.execute(text("CREATE INDEX IF NOT EXISTS idx_vehicle_alerts_active ON vehicle_alerts(resolved_at, severity)"))
            con.execute(text("CREATE INDEX IF NOT EXISTS idx_vehicle_alerts_vehicle ON vehicle_alerts(vehicle_key, resolved_at)"))
            con.execute(text("CREATE INDEX IF NOT EXISTS idx_vehicle_status_transitions_vehicle ON vehicle_status_transitions(vehicle_key, detected_at)"))
            con.execute(text("CREATE INDEX IF NOT EXISTS idx_vehicle_recommendation_vehicle ON vehicle_recommendation_history(vehicle_key, created_at)"))

            self._ensure_sqlite_columns(con, "vehicle_journey_history", {
                "gate_entry_no": "TEXT", "vehicle_no": "TEXT", "deliveries_json": "TEXT",
                "first_seen_i": "TEXT", "first_seen_t": "TEXT", "first_seen_w": "TEXT",
                "first_seen_g": "TEXT", "first_seen_o": "TEXT", "recommended_lp": "TEXT",
                "recommendation_time": "TEXT", "tare_time": "TEXT", "gross_time": "TEXT",
                "pgi_time": "TEXT", "gate_out_time": "TEXT", "tat_t_to_w_minutes": "REAL",
                "tat_w_to_g_minutes": "REAL", "tat_g_to_o_minutes": "REAL", "tat_t_to_o_minutes": "REAL",
                "last_source_status": "TEXT", "last_derived_state": "TEXT", "last_seen_at": "TEXT",
                "created_at": "TEXT", "updated_at": "TEXT", "last_payload_json": "TEXT",
            })
            self._ensure_sqlite_columns(con, "vehicle_alerts", {
                "alert_type": "TEXT", "severity": "TEXT", "escalation_level": "TEXT", "vehicle_key": "TEXT",
                "vehicle_no": "TEXT", "gate_entry_no": "TEXT", "delivery_no": "TEXT", "so_no": "TEXT",
                "so_item": "TEXT", "vehicle_status": "TEXT", "derived_action_state": "TEXT",
                "loading_point": "TEXT", "message": "TEXT", "target_team": "TEXT", "created_at": "TEXT",
                "last_seen_at": "TEXT", "resolved_at": "TEXT", "acknowledged": "INTEGER NOT NULL DEFAULT 0",
                "acknowledged_by": "TEXT", "acknowledged_at": "TEXT", "email_sent_at": "TEXT",
                "email_state_json": "TEXT", "repeat_count": "INTEGER NOT NULL DEFAULT 0", "details_json": "TEXT",
            })


    @staticmethod
    def _ensure_sqlite_columns(con: Any, table_name: str, required_columns: Dict[str, str]) -> None:
        """Add missing non-key columns without dropping or resetting existing data."""
        try:
            rows = con.execute(text("SELECT ordinal_position-1, column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=:name ORDER BY ordinal_position"), {"name": table_name}).fetchall()
            if not rows:
                return
            existing = {str(row[1]) for row in rows}
            for column_name, column_type in required_columns.items():
                if column_name not in existing:
                    con.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))
        except Exception as exc:
            # A transient SQLite lock must reach _run_write() so the whole schema
            # transaction is retried; otherwise the additive migration is silently skipped.
            if isinstance(exc, OperationalError) and VehicleSequencingStore._is_sqlite_busy_error(exc):
                raise
            # The deployed Yard application uses SQLite.  If a different SQLAlchemy
            # backend is configured, CREATE TABLE above still works and this SQLite-
            # specific additive migration is simply skipped.
            LOG.debug("Vehicle Sequencing additive column check skipped for %s: %s", table_name, exc)

    @staticmethod
    def _event_time_for_status(vehicle: Dict[str, Any], status: str) -> Optional[str]:
        return {
            "I": vehicle.get("gate_entry_datetime"),
            "T": vehicle.get("tare_datetime"),
            "W": vehicle.get("gross_datetime"),
            "G": vehicle.get("pgi_datetime"),
            "O": vehicle.get("gate_out_datetime"),
        }.get(status)

    def sync_journey(self, vehicle: Dict[str, Any], now_iso: str) -> None:
        if not self.enabled:
            return
        self.ensure_schema()
        key = vehicle["vehicle_key"]
        source_status = vehicle.get("source_vehicle_status") or ""
        deliveries_json = json.dumps(
            [{k: line.get(k) for k in ("delivery_no", "so_no", "so_item", "required_qty")} for line in vehicle.get("deliveries", [])],
            ensure_ascii=False,
        )
        tat = vehicle.get("tat") or {}
        payload_json = json.dumps(vehicle, ensure_ascii=False, default=str)

        # Everything below is prepared before the write transaction is opened.
        rec_payload = {
            "lp": vehicle.get("recommended_loading_point"),
            "selected": vehicle.get("selected_loading_points") or [],
            "distribution": vehicle.get("loading_point_distribution") or {},
        }
        rec_hash = hashlib.sha1(json.dumps(rec_payload, sort_keys=True).encode("utf-8")).hexdigest()

        def operation() -> None:
            with self.engine.begin() as con:
                existing = con.execute(
                    text("SELECT * FROM vehicle_journey_history WHERE vehicle_key=:vehicle_key"),
                    {"vehicle_key": key},
                ).mappings().fetchone()

                if existing is None:
                    first_seen = {x: None for x in "itwgo"}
                    for st in SOURCE_STATUSES:
                        event_time = self._event_time_for_status(vehicle, st)
                        if event_time and STATUS_RANK.get(source_status, 0) >= STATUS_RANK[st]:
                            first_seen[st.lower()] = event_time
                    if source_status in SOURCE_STATUSES and not first_seen[source_status.lower()]:
                        first_seen[source_status.lower()] = now_iso
                    con.execute(text("""
                        INSERT INTO vehicle_journey_history (
                            vehicle_key, gate_entry_no, vehicle_no, deliveries_json,
                            first_seen_i, first_seen_t, first_seen_w, first_seen_g, first_seen_o,
                            recommended_lp, recommendation_time, tare_time, gross_time, pgi_time, gate_out_time,
                            tat_t_to_w_minutes, tat_w_to_g_minutes, tat_g_to_o_minutes, tat_t_to_o_minutes,
                            last_source_status, last_derived_state, last_seen_at, created_at, updated_at, last_payload_json
                        ) VALUES (
                            :vehicle_key, :gate_entry_no, :vehicle_no, :deliveries_json,
                            :first_seen_i, :first_seen_t, :first_seen_w, :first_seen_g, :first_seen_o,
                            :recommended_lp, :recommendation_time, :tare_time, :gross_time, :pgi_time, :gate_out_time,
                            :tat_t_to_w_minutes, :tat_w_to_g_minutes, :tat_g_to_o_minutes, :tat_t_to_o_minutes,
                            :last_source_status, :last_derived_state, :last_seen_at, :created_at, :updated_at, :last_payload_json
                        )
                    """), {
                        "vehicle_key": key,
                        "gate_entry_no": vehicle.get("gate_entry_no"), "vehicle_no": vehicle.get("vehicle_no"),
                        "deliveries_json": deliveries_json,
                        "first_seen_i": first_seen["i"], "first_seen_t": first_seen["t"], "first_seen_w": first_seen["w"],
                        "first_seen_g": first_seen["g"], "first_seen_o": first_seen["o"],
                        "recommended_lp": vehicle.get("recommended_loading_point"),
                        "recommendation_time": now_iso if vehicle.get("recommended_loading_point") else None,
                        "tare_time": vehicle.get("tare_datetime"), "gross_time": vehicle.get("gross_datetime"),
                        "pgi_time": vehicle.get("pgi_datetime"), "gate_out_time": vehicle.get("gate_out_datetime"),
                        "tat_t_to_w_minutes": tat.get("t_to_w_minutes"), "tat_w_to_g_minutes": tat.get("w_to_g_minutes"),
                        "tat_g_to_o_minutes": tat.get("g_to_o_minutes"), "tat_t_to_o_minutes": tat.get("t_to_o_minutes"),
                        "last_source_status": source_status, "last_derived_state": vehicle.get("derived_action_state"),
                        "last_seen_at": now_iso, "created_at": now_iso, "updated_at": now_iso, "last_payload_json": payload_json,
                    })
                    prior_status = None
                else:
                    first_seen = {st: existing.get(f"first_seen_{st.lower()}") for st in SOURCE_STATUSES}
                    for st in SOURCE_STATUSES:
                        if first_seen[st]:
                            continue
                        event_time = self._event_time_for_status(vehicle, st)
                        if event_time and STATUS_RANK.get(source_status, 0) >= STATUS_RANK[st]:
                            first_seen[st] = event_time
                    if source_status in SOURCE_STATUSES and not first_seen[source_status]:
                        first_seen[source_status] = now_iso
                    prior_status = existing.get("last_source_status") or None
                    recommendation_time = existing.get("recommendation_time")
                    if vehicle.get("recommended_loading_point") != existing.get("recommended_lp"):
                        recommendation_time = now_iso if vehicle.get("recommended_loading_point") else recommendation_time
                    con.execute(text("""
                        UPDATE vehicle_journey_history SET
                            gate_entry_no=:gate_entry_no, vehicle_no=:vehicle_no, deliveries_json=:deliveries_json,
                            first_seen_i=:first_seen_i, first_seen_t=:first_seen_t, first_seen_w=:first_seen_w,
                            first_seen_g=:first_seen_g, first_seen_o=:first_seen_o,
                            recommended_lp=:recommended_lp, recommendation_time=:recommendation_time,
                            tare_time=:tare_time, gross_time=:gross_time, pgi_time=:pgi_time, gate_out_time=:gate_out_time,
                            tat_t_to_w_minutes=:tat_t_to_w_minutes, tat_w_to_g_minutes=:tat_w_to_g_minutes,
                            tat_g_to_o_minutes=:tat_g_to_o_minutes, tat_t_to_o_minutes=:tat_t_to_o_minutes,
                            last_source_status=:last_source_status, last_derived_state=:last_derived_state,
                            last_seen_at=:last_seen_at, updated_at=:updated_at, last_payload_json=:last_payload_json
                        WHERE vehicle_key=:vehicle_key
                    """), {
                        "vehicle_key": key, "gate_entry_no": vehicle.get("gate_entry_no"), "vehicle_no": vehicle.get("vehicle_no"),
                        "deliveries_json": deliveries_json,
                        "first_seen_i": first_seen["I"], "first_seen_t": first_seen["T"], "first_seen_w": first_seen["W"],
                        "first_seen_g": first_seen["G"], "first_seen_o": first_seen["O"],
                        "recommended_lp": vehicle.get("recommended_loading_point"), "recommendation_time": recommendation_time,
                        "tare_time": vehicle.get("tare_datetime"), "gross_time": vehicle.get("gross_datetime"),
                        "pgi_time": vehicle.get("pgi_datetime"), "gate_out_time": vehicle.get("gate_out_datetime"),
                        "tat_t_to_w_minutes": tat.get("t_to_w_minutes"), "tat_w_to_g_minutes": tat.get("w_to_g_minutes"),
                        "tat_g_to_o_minutes": tat.get("g_to_o_minutes"), "tat_t_to_o_minutes": tat.get("t_to_o_minutes"),
                        "last_source_status": source_status, "last_derived_state": vehicle.get("derived_action_state"),
                        "last_seen_at": now_iso, "updated_at": now_iso, "last_payload_json": payload_json,
                    })

                if source_status in SOURCE_STATUSES and prior_status != source_status:
                    con.execute(text("""
                        INSERT INTO vehicle_status_transitions
                        (vehicle_key, gate_entry_no, vehicle_no, from_status, to_status, source_event_time, detected_at)
                        VALUES (:vehicle_key, :gate_entry_no, :vehicle_no, :from_status, :to_status, :source_event_time, :detected_at)
                        ON CONFLICT DO NOTHING
                    """), {
                        "vehicle_key": key, "gate_entry_no": vehicle.get("gate_entry_no"), "vehicle_no": vehicle.get("vehicle_no"),
                        "from_status": prior_status, "to_status": source_status,
                        "source_event_time": self._event_time_for_status(vehicle, source_status), "detected_at": now_iso,
                    })

                last_hash = con.execute(
                    text("SELECT recommendation_hash FROM vehicle_recommendation_history WHERE vehicle_key=:k ORDER BY id DESC LIMIT 1"),
                    {"k": key},
                ).scalar()
                if rec_payload["lp"] and last_hash != rec_hash:
                    con.execute(text("""
                        INSERT INTO vehicle_recommendation_history
                        (vehicle_key, recommended_lp, selected_lps_json, distribution_json, recommendation_hash, created_at)
                        VALUES (:vehicle_key, :recommended_lp, :selected_lps_json, :distribution_json, :recommendation_hash, :created_at)
                    """), {
                        "vehicle_key": key, "recommended_lp": rec_payload["lp"],
                        "selected_lps_json": json.dumps(rec_payload["selected"]),
                        "distribution_json": json.dumps(rec_payload["distribution"]),
                        "recommendation_hash": rec_hash, "created_at": now_iso,
                    })

        self._run_write("sync_journey", operation)

    def _alert_from_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        item = dict(row)
        item["acknowledged"] = bool(item.get("acknowledged"))
        try:
            item["details"] = json.loads(item.pop("details_json") or "{}")
        except Exception:
            item["details"] = {}
        item.pop("email_state_json", None)
        return item

    def get_active_alerts_for_vehicle(self, vehicle_key: str) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        with self.engine.connect() as con:
            rows = con.execute(text("""
                SELECT * FROM vehicle_alerts
                WHERE vehicle_key=:vehicle_key AND resolved_at IS NULL
                ORDER BY CASE severity WHEN 'CRITICAL' THEN 1 WHEN 'URGENT' THEN 2 WHEN 'WARNING' THEN 3 WHEN 'SUCCESS' THEN 4 ELSE 5 END,
                         created_at ASC
            """), {"vehicle_key": vehicle_key}).mappings().all()
        return [self._alert_from_row(dict(r)) for r in rows]

    def get_active_alerts(self) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        with self.engine.connect() as con:
            rows = con.execute(text("""
                SELECT * FROM vehicle_alerts WHERE resolved_at IS NULL
                ORDER BY CASE severity WHEN 'CRITICAL' THEN 1 WHEN 'URGENT' THEN 2 WHEN 'WARNING' THEN 3 WHEN 'SUCCESS' THEN 4 ELSE 5 END,
                         created_at ASC
            """)).mappings().all()
        return [self._alert_from_row(dict(r)) for r in rows]

    def sync_alerts(
        self,
        vehicle: Dict[str, Any],
        desired: Sequence[Dict[str, Any]],
        now_iso: str,
        emailer: "SMTPEmailNotifier",
    ) -> List[Dict[str, Any]]:
        """Synchronise the desired alert set without ever duplicating a stable alert ID.

        ``alert_id`` is deliberately stable across polls.  A previously resolved alert
        can therefore become true again later for the same vehicle/delivery.  The old
        implementation looked only at unresolved rows, then attempted a fresh INSERT;
        SQLite correctly rejected that INSERT because ``alert_id`` is the primary key.

        We now load the vehicle's full alert history, reactivate a resolved row in place,
        update an active row in place, and only insert when the ID has never existed.
        Reactivation starts a new notification episode: acknowledgement and email-level
        state are reset, while the durable row / stable ID are retained.
        """
        if not self.enabled:
            return [dict(x) for x in desired]
        self.ensure_schema()

        desired_by_id = {a["alert_id"]: dict(a) for a in desired if a.get("alert_id")}

        # Prepare all per-alert values before the write transaction is opened.
        prepared_alerts: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        for alert_id, alert in desired_by_id.items():
            details_json = json.dumps(alert.get("details") or {}, ensure_ascii=False, default=str)
            level_key = f"{alert.get('severity')}:{alert.get('escalation_level') or 'BASE'}"
            common_params = {
                **{k: alert.get(k) for k in (
                    "alert_id", "alert_type", "severity", "escalation_level", "vehicle_key",
                    "vehicle_no", "gate_entry_no", "delivery_no", "so_no", "so_item",
                    "vehicle_status", "derived_action_state", "loading_point", "message", "target_team",
                )},
                "last_seen_at": now_iso,
                "details_json": details_json,
            }
            prepared_alerts[alert_id] = (level_key, common_params)

        def operation() -> List[Tuple[Dict[str, Any], str]]:
            # Rebuilt from scratch on every attempt: a rolled-back attempt must not leak
            # e-mail candidates into the retry.
            send_candidates: List[Tuple[Dict[str, Any], str]] = []
            with self.engine.begin() as con:
                # IMPORTANT: include resolved rows.  Stable IDs are reused when a condition
                # disappears and later recurs; excluding resolved rows causes PK collisions.
                history_rows = con.execute(
                    text("SELECT * FROM vehicle_alerts WHERE vehicle_key=:vehicle_key"),
                    {"vehicle_key": vehicle["vehicle_key"]},
                ).mappings().all()
                history = {str(r["alert_id"]): dict(r) for r in history_rows}
                active_existing = {
                    alert_id: row for alert_id, row in history.items()
                    if not row.get("resolved_at")
                }

                for alert_id, alert in desired_by_id.items():
                    prior = history.get(alert_id)
                    level_key, common_params = prepared_alerts[alert_id]

                    if prior is None:
                        # OR IGNORE is an extra guard for a rare concurrent writer between
                        # SELECT and INSERT.  The service snapshot lock already serialises
                        # normal in-process refreshes, but this prevents a hard API failure.
                        result = con.execute(text("""
                            INSERT INTO vehicle_alerts (
                                alert_id, alert_type, severity, escalation_level, vehicle_key, vehicle_no, gate_entry_no,
                                delivery_no, so_no, so_item, vehicle_status, derived_action_state, loading_point,
                                message, target_team, created_at, last_seen_at, resolved_at, acknowledged,
                                acknowledged_by, acknowledged_at, email_sent_at, email_state_json, repeat_count, details_json
                            ) VALUES (
                                :alert_id, :alert_type, :severity, :escalation_level, :vehicle_key, :vehicle_no, :gate_entry_no,
                                :delivery_no, :so_no, :so_item, :vehicle_status, :derived_action_state, :loading_point,
                                :message, :target_team, :created_at, :last_seen_at, NULL, 0,
                                NULL, NULL, NULL, '[]', 0, :details_json
                            )
                            ON CONFLICT DO NOTHING
                        """), {**common_params, "created_at": now_iso})
                        if getattr(result, "rowcount", 0):
                            send_candidates.append((alert, level_key))
                        else:
                            # Another request/process inserted the stable ID first.  Convert
                            # this into an idempotent update instead of surfacing IntegrityError.
                            raced = con.execute(
                                text("SELECT * FROM vehicle_alerts WHERE alert_id=:alert_id"),
                                {"alert_id": alert_id},
                            ).mappings().fetchone()
                            if raced:
                                prior = dict(raced)
                                history[alert_id] = prior
                                if prior.get("resolved_at"):
                                    con.execute(text("""
                                        UPDATE vehicle_alerts SET
                                            alert_type=:alert_type, severity=:severity, escalation_level=:escalation_level,
                                            vehicle_key=:vehicle_key, vehicle_no=:vehicle_no, gate_entry_no=:gate_entry_no,
                                            delivery_no=:delivery_no, so_no=:so_no, so_item=:so_item,
                                            vehicle_status=:vehicle_status, derived_action_state=:derived_action_state,
                                            loading_point=:loading_point, message=:message, target_team=:target_team,
                                            created_at=:created_at, last_seen_at=:last_seen_at, resolved_at=NULL,
                                            acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL,
                                            email_sent_at=NULL, email_state_json='[]',
                                            repeat_count=COALESCE(repeat_count, 0)+1, details_json=:details_json
                                        WHERE alert_id=:alert_id
                                    """), {**common_params, "created_at": now_iso})
                                    send_candidates.append((alert, level_key))
                        continue

                    if prior.get("resolved_at"):
                        # Same logical alert has recurred after being resolved.  Reactivate
                        # the existing primary-key row instead of inserting a duplicate.
                        con.execute(text("""
                            UPDATE vehicle_alerts SET
                                alert_type=:alert_type, severity=:severity, escalation_level=:escalation_level,
                                vehicle_key=:vehicle_key, vehicle_no=:vehicle_no, gate_entry_no=:gate_entry_no,
                                delivery_no=:delivery_no, so_no=:so_no, so_item=:so_item,
                                vehicle_status=:vehicle_status, derived_action_state=:derived_action_state,
                                loading_point=:loading_point, message=:message, target_team=:target_team,
                                created_at=:created_at, last_seen_at=:last_seen_at, resolved_at=NULL,
                                acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL,
                                email_sent_at=NULL, email_state_json='[]',
                                repeat_count=COALESCE(repeat_count, 0)+1, details_json=:details_json
                            WHERE alert_id=:alert_id
                        """), {**common_params, "created_at": now_iso})
                        send_candidates.append((alert, level_key))
                        continue

                    escalated = (
                        prior.get("severity") != alert.get("severity")
                        or (prior.get("escalation_level") or "") != (alert.get("escalation_level") or "")
                    )
                    con.execute(text("""
                        UPDATE vehicle_alerts SET
                            alert_type=:alert_type, severity=:severity, escalation_level=:escalation_level,
                            vehicle_no=:vehicle_no, gate_entry_no=:gate_entry_no, delivery_no=:delivery_no,
                            so_no=:so_no, so_item=:so_item, vehicle_status=:vehicle_status,
                            derived_action_state=:derived_action_state, loading_point=:loading_point,
                            message=:message, target_team=:target_team, last_seen_at=:last_seen_at,
                            resolved_at=NULL, repeat_count=COALESCE(repeat_count, 0)+1, details_json=:details_json,
                            acknowledged=CASE WHEN :escalated=1 THEN 0 ELSE acknowledged END,
                            acknowledged_by=CASE WHEN :escalated=1 THEN NULL ELSE acknowledged_by END,
                            acknowledged_at=CASE WHEN :escalated=1 THEN NULL ELSE acknowledged_at END
                        WHERE alert_id=:alert_id
                    """), {**common_params, "escalated": 1 if escalated else 0})

                    try:
                        sent_levels = set(json.loads(prior.get("email_state_json") or "[]"))
                    except Exception:
                        sent_levels = set()
                    if escalated and level_key not in sent_levels:
                        send_candidates.append((alert, level_key))

                # Resolve only alerts that were active at the beginning of this sync.
                # Historical resolved rows stay untouched.
                for alert_id in active_existing:
                    if alert_id not in desired_by_id:
                        con.execute(
                            text("UPDATE vehicle_alerts SET resolved_at=:now, last_seen_at=:now WHERE alert_id=:alert_id AND resolved_at IS NULL"),
                            {"now": now_iso, "alert_id": alert_id},
                        )
            return send_candidates

        send_candidates = self._run_write("sync_alerts", operation)

        # Network I/O is intentionally outside the database transaction.
        for alert, level_key in send_candidates:
            ok, error = emailer.send_alert(alert)
            if not ok:
                if error:
                    LOG.info("Vehicle alert email not sent for %s: %s", alert.get("alert_id"), error)
                continue
            self._record_email_sent(alert["alert_id"], level_key, now_iso)

        return self.get_active_alerts_for_vehicle(vehicle["vehicle_key"])

    def _record_email_sent(self, alert_id: str, level_key: str, now_iso: str) -> None:
        """Persist a successful e-mail send.  Runs after SMTP, never while SMTP is in progress."""

        def operation() -> None:
            with self.engine.begin() as con:
                row = con.execute(
                    text("SELECT email_state_json FROM vehicle_alerts WHERE alert_id=:id"),
                    {"id": alert_id},
                ).mappings().fetchone()
                try:
                    sent = set(json.loads((row or {}).get("email_state_json") or "[]"))
                except Exception:
                    sent = set()
                sent.add(level_key)
                con.execute(text("""
                    UPDATE vehicle_alerts SET email_sent_at=:now, email_state_json=:state WHERE alert_id=:id
                """), {"now": now_iso, "state": json.dumps(sorted(sent)), "id": alert_id})

        self._run_write("sync_alerts.email_state", operation)

    def resolve_alerts_for_absent_vehicles(self, active_vehicle_keys: Sequence[str], now_iso: str) -> None:
        """Resolve alerts for journeys no longer present in a freshly valid Gate snapshot."""
        if not self.enabled:
            return
        self.ensure_schema()
        keys = [str(k) for k in active_vehicle_keys if k]
        # Statement and parameters are built before the write transaction is opened.
        if not keys:
            statement = "UPDATE vehicle_alerts SET resolved_at=:now WHERE resolved_at IS NULL"
            params: Dict[str, Any] = {"now": now_iso}
        else:
            placeholders = ",".join(f":k{i}" for i in range(len(keys)))
            statement = (
                f"UPDATE vehicle_alerts SET resolved_at=:now WHERE resolved_at IS NULL AND vehicle_key NOT IN ({placeholders})"
            )
            params = {"now": now_iso, **{f"k{i}": key for i, key in enumerate(keys)}}

        def operation() -> None:
            with self.engine.begin() as con:
                con.execute(text(statement), params)

        self._run_write("resolve_absent_vehicle_alerts", operation)

    def get_completed_today(self, day_iso: str) -> List[Dict[str, Any]]:
        """Return O journeys seen today from history, for Completed Today persistence."""
        if not self.enabled:
            return []
        with self.engine.connect() as con:
            rows = con.execute(text("""
                SELECT vehicle_key, last_payload_json
                FROM vehicle_journey_history
                WHERE last_source_status='O'
                  AND (substr(COALESCE(gate_out_time, ''), 1, 10)=:day
                       OR substr(COALESCE(first_seen_o, ''), 1, 10)=:day)
                ORDER BY COALESCE(gate_out_time, first_seen_o, updated_at) DESC
            """), {"day": day_iso}).mappings().all()
        output: List[Dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row.get("last_payload_json") or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                continue
            payload["vehicle_key"] = payload.get("vehicle_key") or row.get("vehicle_key")
            payload["source_vehicle_status"] = "O"
            payload["source_vehicle_status_label"] = _status_label("O")
            payload["effective_vehicle_status"] = "O"
            payload["effective_vehicle_status_label"] = _status_label("O")
            payload["derived_action_state"] = "COMPLETED"
            payload["from_history"] = True
            payload["active_alerts"] = []
            output.append(payload)
        return output

    def acknowledge_alert(self, alert_id: str, acknowledged_by: str) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        self.ensure_schema()
        now_iso = _iso_utc()

        def operation() -> Optional[Dict[str, Any]]:
            # UPDATE + history INSERT + re-SELECT stay in ONE transaction.
            with self.engine.begin() as con:
                existing = con.execute(text("SELECT * FROM vehicle_alerts WHERE alert_id=:id"), {"id": alert_id}).mappings().fetchone()
                if not existing:
                    return None
                con.execute(text("""
                    UPDATE vehicle_alerts SET acknowledged=1, acknowledged_by=:by, acknowledged_at=:at
                    WHERE alert_id=:id
                """), {"by": acknowledged_by, "at": now_iso, "id": alert_id})
                con.execute(text("""
                    INSERT INTO vehicle_alert_ack_history(alert_id, acknowledged_by, acknowledged_at)
                    VALUES (:id, :by, :at)
                """), {"id": alert_id, "by": acknowledged_by, "at": now_iso})
                updated = con.execute(text("SELECT * FROM vehicle_alerts WHERE alert_id=:id"), {"id": alert_id}).mappings().fetchone()
                return dict(updated) if updated else None

        updated_row = self._run_write("acknowledge_alert", operation)
        return self._alert_from_row(updated_row) if updated_row else None


# -----------------------------------------------------------------------------
# Email channel (free SMTP, entirely optional)
# -----------------------------------------------------------------------------
class SMTPEmailNotifier:
    TEAM_ENV = {
        "LOGISTICS": "LOGISTICS_ALERT_EMAILS",
        "FINISHING": "FINISHING_ALERT_EMAILS",
        "PGI": "PGI_ALERT_EMAILS",
        "SECURITY": "SECURITY_ALERT_EMAILS",
    }

    def __init__(self) -> None:
        self.host = _clean(os.getenv("SMTP_HOST"))
        self.port = int(os.getenv("SMTP_PORT", "587") or 587)
        self.username = _clean(os.getenv("SMTP_USERNAME"))
        self.password = os.getenv("SMTP_PASSWORD", "")
        self.use_tls = _truthy(os.getenv("SMTP_USE_TLS", "1"))
        self.from_email = _clean(os.getenv("VEHICLE_ALERT_FROM_EMAIL")) or self.username

    def recipients_for(self, target_team: str) -> List[str]:
        teams = [x.strip().upper() for x in re.split(r"[,;+]", target_team or "") if x.strip()]
        recipients: List[str] = []
        for team in teams:
            env_name = self.TEAM_ENV.get(team)
            if not env_name:
                continue
            recipients.extend(x.strip() for x in os.getenv(env_name, "").split(",") if x.strip())
        return list(dict.fromkeys(recipients))

    def send_alert(self, alert: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        recipients = self.recipients_for(_clean(alert.get("target_team")))
        if not self.host or not self.from_email or not recipients:
            return False, "SMTP or team recipient configuration is unavailable"

        msg = EmailMessage()
        msg["From"] = self.from_email
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = f"[{alert.get('severity', 'INFO')}] Vehicle Sequencing - {alert.get('alert_type', 'Alert')} - {alert.get('vehicle_no', '')}"
        details = alert.get("details") or {}
        body_lines = [
            str(alert.get("message") or "Vehicle Sequencing alert"),
            "",
            f"Vehicle: {alert.get('vehicle_no') or '-'}",
            f"Gate Entry: {alert.get('gate_entry_no') or '-'}",
            f"Journey Stage: {_status_label(alert.get('vehicle_status'))}",
            f"Operational Action: {str(alert.get('derived_action_state') or '-').replace('_', ' ').title()}",
            f"Delivery: {alert.get('delivery_no') or '-'}",
            f"SO / Item: {alert.get('so_no') or '-'} / {alert.get('so_item') or '-'}",
            f"Loading Point: {alert.get('loading_point') or '-'}",
        ]
        if details:
            body_lines.extend(["", "Details:", json.dumps(details, ensure_ascii=False, indent=2, default=str)])
        msg.set_content("\n".join(body_lines))

        try:
            with smtplib.SMTP(self.host, self.port, timeout=20) as smtp:
                if self.use_tls:
                    smtp.starttls()
                if self.username:
                    smtp.login(self.username, self.password)
                smtp.send_message(msg)
            return True, None
        except Exception as exc:
            LOG.warning("Vehicle Sequencing SMTP send failed: %s", exc)
            return False, str(exc)


# -----------------------------------------------------------------------------
# Central alert engine
# -----------------------------------------------------------------------------

def _stable_alert_id(*parts: Any) -> str:
    canonical = "|".join(_clean_code(x) for x in parts)
    return "VS-" + hashlib.sha1(canonical.encode("utf-8", errors="ignore")).hexdigest()[:24].upper()


def _alert(
    vehicle: Dict[str, Any], alert_type: str, severity: str, message: str, target_team: str,
    *, line: Optional[Dict[str, Any]] = None, loading_point: Optional[str] = None,
    escalation_level: str = "BASE", details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    line = line or {}
    alert_id = _stable_alert_id(
        alert_type, vehicle.get("gate_entry_no"), vehicle.get("vehicle_no"),
        line.get("delivery_no"), line.get("so_no"), line.get("so_item"), target_team,
    )
    return {
        "alert_id": alert_id,
        "alert_type": alert_type,
        "severity": severity,
        "escalation_level": escalation_level,
        "vehicle_key": vehicle["vehicle_key"],
        "vehicle_no": vehicle.get("vehicle_no"),
        "gate_entry_no": vehicle.get("gate_entry_no"),
        "delivery_no": line.get("delivery_no"),
        "so_no": line.get("so_no"),
        "so_item": line.get("so_item"),
        "vehicle_status": vehicle.get("source_vehicle_status"),
        "vehicle_status_label": vehicle.get("source_vehicle_status_label") or _status_label(vehicle.get("source_vehicle_status")),
        "derived_action_state": vehicle.get("derived_action_state"),
        "loading_point": loading_point if loading_point is not None else vehicle.get("recommended_loading_point"),
        "message": message,
        "target_team": target_team,
        "details": details or {},
    }


def build_desired_alerts(vehicle: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return at most one operational alert per vehicle.

    Delivery/SO detail lives inside ``details.blocked_lines``.  The previous
    per-line alert fan-out produced dozens of CRITICAL cards for a handful of
    waiting trucks and obscured the actual operating queue.
    """
    status = vehicle.get("source_vehicle_status") or ""
    state = vehicle.get("derived_action_state") or ""
    alerts: List[Dict[str, Any]] = []

    if status == "O" or state == "COMPLETED":
        return []

    if state == "SECURITY_RELEASE":
        stale_w = status == "W"
        message = (
            f"PGI COMPLETE - Vehicle {vehicle.get('vehicle_no')} has billing completion evidence while the Gate truck stage still shows Loading Done - PGI Pending. "
            "Release through Security after the normal gate check and correct the stale journey stage."
            if stale_w
            else f"SEND TO GATE - Vehicle {vehicle.get('vehicle_no')} billing is complete."
        )
        alerts.append(_alert(
            vehicle, "SECURITY_RELEASE", "SUCCESS", message, "SECURITY",
            escalation_level="RELEASE",
            details={
                "headline": "Send to gate",
                "why": (
                    "PGI timestamp/status confirms billing is complete although the Gate journey stage has not yet advanced."
                    if stale_w else "The Gate journey stage confirms PGI/billing is complete."
                ),
                "action": "Send the truck to the gate after the normal security check.",
                "reason_code": "PGI_STATUS_CONFLICT" if stale_w else "SECURITY_RELEASE",
                "pgi_datetime": vehicle.get("pgi_datetime"),
                "source_vehicle_status": status,
            },
            loading_point="",
        ))
        return alerts

    if state == "PGI_REQUIRED":
        elapsed = float(vehicle.get("elapsed_alert_minutes") or 0.0)
        if elapsed >= PGI_CRITICAL_MINUTES:
            severity, level = "CRITICAL", "PGI_30_PLUS"
            message = f"CRITICAL PGI DELAY - Vehicle {vehicle.get('vehicle_no')} has been waiting for PGI for {elapsed:.0f} minutes. Do PGI now."
        elif elapsed >= PGI_ESCALATION_MINUTES:
            severity, level = "URGENT", "PGI_20"
            message = f"PGI ESCALATION - Vehicle {vehicle.get('vehicle_no')} has been pending PGI for {elapsed:.0f} minutes."
        elif elapsed >= PGI_REMINDER_MINUTES:
            severity, level = "URGENT", "PGI_10"
            message = f"PGI REMINDER - Vehicle {vehicle.get('vehicle_no')} has been pending PGI for {elapsed:.0f} minutes."
        else:
            severity, level = "URGENT", "PGI_INITIAL"
            message = f"DO PGI - Vehicle {vehicle.get('vehicle_no')} loading is complete."
        alerts.append(_alert(
            vehicle, "PGI_REQUIRED", severity, message, "PGI",
            escalation_level=level,
            details={
                "headline": "Do PGI",
                "why": f"Gross/loading is complete and PGI has been pending for {elapsed:.0f} minutes.",
                "action": "Complete PGI/billing now. Material readiness no longer blocks this vehicle.",
                "reason_code": "PGI_REQUIRED",
                "gross_datetime": vehicle.get("gross_datetime"),
                "pgi_pending_minutes": elapsed,
            },
            loading_point="",
        ))
        return alerts

    if state == "HOLD_FOR_SHARED_MATERIAL":
        reasons = vehicle.get("decision_reasons") or []
        reason = reasons[0] if reasons else {
            "code": "SHARED_FG_POOL_CONTENTION",
            "title": "Earlier truck has some of the same plates",
            "detail": "Ready plates are in the yard, but an earlier truck already has first use of some of the same Batch IDs.",
            "action": "Wait. After the earlier truck loads or leaves, refresh the screen.",
        }
        blocker_names = ", ".join(
            str(item.get("vehicle_no") or "earlier truck")
            for item in (vehicle.get("shared_blocking_vehicles") or [])
        ) or "earlier truck"
        alerts.append(_alert(
            vehicle,
            "SHARED_FG_POOL_CONTENTION",
            "CRITICAL" if status == "T" else "WARNING",
            f"WAIT {vehicle.get('vehicle_no')} - plates are with earlier truck {blocker_names}.",
            "LOGISTICS",
            line=None,
            loading_point="",
            details={
                "headline": reason.get("title"),
                "why": reason.get("detail"),
                "action": reason.get("action"),
                "truck_action": "WAIT. Do not send this truck to loading yet.",
                "plate_preparation": "Do not take the listed Batch IDs. They are kept for the earlier truck.",
                "reason_code": "SHARED_FG_POOL_CONTENTION",
                "required_qty": vehicle.get("overall_required_qty"),
                "fg_weight": vehicle.get("overall_fg_weight"),
                "shared_pool_shortfall": vehicle.get("shared_pool_shortfall"),
                "shared_pool_allocations": vehicle.get("shared_pool_allocations") or [],
                "blocking_vehicles": vehicle.get("shared_blocking_vehicles") or [],
                "blocking_batches_preview": (vehicle.get("shared_blocking_batches") or [])[:8],
            },
        ))
        return alerts

    if state == "REVIEW_REQUIRED":
        reasons = vehicle.get("decision_reasons") or []
        reason = reasons[0] if reasons else {
            "code": "REVIEW_REQUIRED",
            "title": "Source data needs attention",
            "detail": "The current Gate/SAP data is not sufficient for an automatic vehicle instruction.",
            "action": "Review the delivery lines and correct the missing or ambiguous source field.",
            "severity": "WARNING",
        }
        severity = str(reason.get("severity") or "WARNING").upper()
        if status == "T" and severity == "WARNING":
            severity = "URGENT"
        route_text = (
            f" Recommended destination: {vehicle.get('recommended_loading_point')}."
            if vehicle.get("recommended_loading_point") else " The loading destination cannot be confirmed from the current source data."
        )
        blocked_lines = [
            {
                "delivery_no": line.get("delivery_no"), "so_no": line.get("so_no"), "so_item": line.get("so_item"),
                "required_qty": line.get("required_qty"), "fg_weight": line.get("fg_weight"),
                "rehandling_fg_weight": line.get("rehandling_fg_weight"), "wip_weight": line.get("wip_weight"),
                "blank_weight": line.get("blank_weight"), "shortfall": line.get("shortfall"),
                "match_method": line.get("match_method"), "loading_point": line.get("recommended_loading_point"),
            }
            for line in vehicle.get("deliveries", []) if not line.get("ready")
        ]
        message = (
            f"{vehicle.get('vehicle_no')} — {reason.get('title')}. {reason.get('detail')}"
            f"{route_text} ACTION: {reason.get('action')}"
        )
        alerts.append(_alert(
            vehicle, str(reason.get("code") or "REVIEW_REQUIRED"), severity,
            message, "LOGISTICS", line=None,
            loading_point=vehicle.get("recommended_loading_point"),
            details={
                "headline": reason.get("title"),
                "why": reason.get("detail"),
                "action": reason.get("action"),
                "reason_code": reason.get("code"),
                "required_qty": vehicle.get("overall_required_qty") if vehicle.get("overall_required_qty_complete") else None,
                "matched_material_weight": vehicle.get("overall_matched_material_weight"),
                "fg_weight": vehicle.get("overall_fg_weight"),
                "rehandling_fg_weight": vehicle.get("overall_rehandling_fg_weight"),
                "storage_data_issue_fg_weight": vehicle.get("overall_storage_data_issue_fg_weight"),
                "wip_weight": vehicle.get("overall_wip_weight"),
                "blank_weight": vehicle.get("overall_blank_weight"),
                "shortfall": vehicle.get("overall_shortfall"),
                "routing_confidence": vehicle.get("routing_confidence"),
                "validation": vehicle.get("validation") or {},
                "blocked_lines": blocked_lines,
            },
        ))
        return alerts

    zero_lines = [line for line in vehicle.get("deliveries", []) if line.get("del_qty_zero")]
    if zero_lines:
        blocked = [
            {k: line.get(k) for k in ("delivery_no", "so_no", "so_item", "required_qty", "fg_weight", "wip_weight", "blank_weight")}
            for line in zero_lines
        ]
        alerts.append(_alert(
            vehicle, "HOLD_MATERIAL_NOT_READY", "CRITICAL",
            f"HOLD {vehicle.get('vehicle_no')} — one or more Gate delivery lines have Del Qty = 0. Do not send to a loading point.",
            "LOGISTICS,FINISHING", line=None,
            loading_point=vehicle.get("recommended_loading_point"),
            details={
                "headline": "Delivery quantity is zero — vehicle cannot be released",
                "why": f"{len(zero_lines)} delivery line(s) have Del Qty = 0 in the Gate feed.",
                "action": "Logistics must keep the vehicle on hold; correct Del Qty and prioritize WIP only where WIP actually exists.",
                "reason_code": "DEL_QTY_ZERO",
                "required_qty": vehicle.get("overall_required_qty"),
                "fg_weight": vehicle.get("overall_fg_weight"),
                "wip_weight": vehicle.get("overall_wip_weight"),
                "blocked_lines": blocked,
            },
        ))
        return alerts

    if state in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"} and vehicle.get("do_hold_alert"):
        wip_rows = [b for b in (vehicle.get("do_batches") or []) if b.get("readiness") == "WIP"]
        shown = ", ".join(f"{b.get('batch')} ({b.get('so_no')}/{b.get('so_item')}, {b.get('current_bin') or 'bin ?'})" for b in wip_rows[:8])
        why = f"Dispatch-approved batch(es) of {vehicle.get('created_do_id')} are still WIP: {shown}."
        action = "Keep the truck waiting. Finish exactly these approved batches; no substitute batch is selected."
        alerts.append(_alert(
            vehicle, "VEHICLE_MATERIAL_HOLD", "CRITICAL" if status == "T" else "WARNING",
            f"HOLD {vehicle.get('vehicle_no')} — {why} ACTION: {action}", "LOGISTICS,FINISHING",
            line=None, loading_point=vehicle.get("recommended_loading_point"),
            details={"headline": "Approved DO batch is WIP", "why": why, "action": action,
                     "reason_code": "DO_BATCH_WIP", "created_do_id": vehicle.get("created_do_id"),
                     "wip_batches": [{k: b.get(k) for k in ("batch", "so_no", "so_item", "current_bin", "planned_weight_t")} for b in wip_rows]},
        ))
        return alerts

    if state in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"}:
        blocked_lines = []
        for line in vehicle.get("deliveries", []):
            if line.get("ready"):
                continue
            blocked_lines.append({
                "delivery_no": line.get("delivery_no"), "so_no": line.get("so_no"), "so_item": line.get("so_item"),
                "required_qty": line.get("required_qty"), "fg_weight": line.get("fg_weight"),
                "rehandling_fg_weight": line.get("rehandling_fg_weight"), "wip_weight": line.get("wip_weight"),
                "blank_weight": line.get("blank_weight"), "shortfall": line.get("shortfall"),
                "loading_point": line.get("recommended_loading_point"), "match_method": line.get("match_method"),
            })

        total_wip = float(vehicle.get("overall_wip_weight") or 0.0)
        total_blank = float(vehicle.get("overall_blank_weight") or 0.0)
        required = float(vehicle.get("overall_required_qty") or 0.0)
        fg = float(vehicle.get("overall_fg_weight") or 0.0)
        shortfall = float(vehicle.get("overall_shortfall") or 0.0)
        severity = "CRITICAL" if status == "T" else "WARNING"

        if total_wip > 0:
            headline = "Vehicle is waiting for FG plates"
            if shortfall > WEIGHT_TOLERANCE_TONS and fg >= required - WEIGHT_TOLERANCE_TONS:
                why = (
                    f"The vehicle has {fg:.2f} T of Status=FG material in total against {required:.2f} T required, but one or more specific SO/item pools are still short by {shortfall:.2f} T. "
                    f"Surplus FG material from another SO/item cannot substitute for that shortage; WIP is {total_wip:.2f} T."
                )
            else:
                why = f"Truck needs {required:.2f} T; FG ready {fg:.2f} T; WIP {total_wip:.2f} T; short {shortfall:.2f} T."
            action = "Keep the truck waiting and finish the affected WIP first. Recheck after Status becomes FG."
            team = "LOGISTICS,FINISHING"
        elif total_blank > 0:
            headline = "Plate Status needs correction"
            why = f"Truck needs {required:.2f} T; FG ready {fg:.2f} T; {total_blank:.2f} T has a Status other than FG/WIP; short {shortfall:.2f} T."
            action = "Keep the truck waiting and correct the material sheet Status to FG or WIP."
            team = "LOGISTICS"
        else:
            headline = "FG plates are below the SO/item requirement"
            why = f"Truck needs {required:.2f} T; FG ready {fg:.2f} T; short {shortfall:.2f} T."
            action = "Keep the truck waiting until the affected SO/item has enough FG plates."
            team = "LOGISTICS,FINISHING"

        alerts.append(_alert(
            vehicle, "VEHICLE_MATERIAL_HOLD", severity,
            f"HOLD {vehicle.get('vehicle_no')} — {why} ACTION: {action}",
            team, line=None, loading_point=vehicle.get("recommended_loading_point"),
            details={
                "headline": headline, "why": why, "action": action,
                "reason_code": "VEHICLE_MATERIAL_HOLD",
                "required_qty": vehicle.get("overall_required_qty"),
                "matched_material_weight": vehicle.get("overall_matched_material_weight"),
                "fg_weight": vehicle.get("overall_fg_weight"),
                "rehandling_fg_weight": vehicle.get("overall_rehandling_fg_weight"),
                "storage_data_issue_fg_weight": vehicle.get("overall_storage_data_issue_fg_weight"),
                "wip_weight": vehicle.get("overall_wip_weight"),
                "blank_weight": vehicle.get("overall_blank_weight"),
                "shortfall": vehicle.get("overall_shortfall"),
                "blocked_lines": blocked_lines,
            },
        ))
        return alerts

    if state == "SEND_TO_LOADING_POINT":
        elapsed = float(vehicle.get("elapsed_alert_minutes") or 0.0)
        level = "T_WAITING_ESCALATION" if elapsed >= T_WAIT_ESCALATION_MINUTES else "SEND_NOW"
        severity = "CRITICAL" if elapsed >= T_WAIT_ESCALATION_MINUTES else "URGENT"
        truck_action = vehicle.get("truck_action") or f"Send the truck to {vehicle.get('recommended_loading_point') or 'the recommended loading point'}."
        finishing_action = vehicle.get("finishing_action") or "Finishing/Yard should load the selected FG plates directly from their current bins using the bay cranes."
        target_team = "LOGISTICS,FINISHING"
        message = (
            f"VEHICLE READY - {vehicle.get('vehicle_no')}. {truck_action} {finishing_action}"
            if level == "SEND_NOW"
            else f"VEHICLE STILL WAITING FOR LOADING - {vehicle.get('vehicle_no')}. {truck_action} {finishing_action}"
        )
        alerts.append(_alert(
            vehicle, "VEHICLE_READY_SEND_NOW", severity, message, target_team, line=None,
            escalation_level=level,
            details={
                "headline": "Load now",
                "why": f"Truck needs {float(vehicle.get('overall_required_qty') or 0):.2f} T; FG ready {float(vehicle.get('overall_fg_weight') or 0):.2f} T. Truck movement is minimised by using one loading point per required bay.",
                "action": truck_action,
                "truck_action": truck_action,
                "plate_preparation": finishing_action,
                "reason_code": "VEHICLE_READY_SEND_NOW",
                "required_qty": vehicle.get("overall_required_qty"),
                "ready_qty": vehicle.get("overall_fg_weight"),
                "primary_bins": vehicle.get("primary_bins"),
                "selected_bays": vehicle.get("selected_bays") or [],
                "selected_loading_points": vehicle.get("selected_loading_points") or [],
                "truck_stop_count": vehicle.get("truck_stop_count"),
                "target_staging_bins": vehicle.get("target_staging_bins") or {},
                "plate_move_count": 0,
                "plate_move_weight": 0.0,
                "pre_shift_count": vehicle.get("pre_shift_count"),
                "pre_shift_weight": vehicle.get("pre_shift_weight"),
                "direct_crane_batch_count": vehicle.get("direct_crane_batch_count"),
                "direct_crane_weight": vehicle.get("direct_crane_weight"),
                "plate_plan_preview": (vehicle.get("plate_plan") or [])[:8],
                "tare_wait_minutes": elapsed,
            },
        ))
        return alerts

    if state == "PLAN_LOADING_POINT":
        truck_action = vehicle.get("truck_action") or f"Plan {vehicle.get('recommended_loading_point') or 'the recommended loading point'} before tare completion."
        finishing_action = vehicle.get("finishing_action") or "Plan direct crane loading from the selected batches' current bins within each required bay."
        alerts.append(_alert(
            vehicle, "VEHICLE_ENTERED_PLANNING", "INFO",
            f"VEHICLE ENTERED - advance plan for {vehicle.get('vehicle_no')}. {truck_action} {finishing_action}",
            "LOGISTICS,FINISHING", line=None, escalation_level="PLANNING",
            details={
                "headline": "Keep truck ready",
                "why": "Vehicle is inside the plant before tare and the direct crane loading plan can be prepared from the selected batches' current bins.",
                "action": truck_action,
                "truck_action": truck_action,
                "plate_preparation": finishing_action,
                "reason_code": "VEHICLE_ENTERED_PLANNING",
                "required_qty": vehicle.get("overall_required_qty"), "fg_ready": vehicle.get("overall_fg_weight"),
                "wip": vehicle.get("overall_wip_weight"), "selected_bays": vehicle.get("selected_bays") or [],
                "selected_loading_points": vehicle.get("selected_loading_points") or [],
                "plate_plan_preview": (vehicle.get("plate_plan") or [])[:8],
            },
        ))
    return alerts


# -----------------------------------------------------------------------------
# Workload, queueing, counters and response assembly
# -----------------------------------------------------------------------------

def _sort_time(value: Optional[str], default_high: bool = True) -> float:
    if not value:
        return float("inf") if default_high else 0.0
    try:
        return datetime.fromisoformat(value).timestamp()
    except Exception:
        return float("inf") if default_high else 0.0


def _vehicle_sort_key(vehicle: Dict[str, Any]) -> Tuple[Any, ...]:
    state = vehicle.get("derived_action_state")
    order = {
        "SEND_TO_LOADING_POINT": 1,
        "HOLD_FOR_SHARED_MATERIAL": 2,
        "URGENT_HOLD_FOR_FINISHING": 3,
        "HOLD_FOR_FINISHING": 4,
        "REVIEW_REQUIRED": 5,
        "PLAN_LOADING_POINT": 6,
        "PGI_REQUIRED": 7,
        "SECURITY_RELEASE": 8,
        "COMPLETED": 9,
    }.get(state, 9)
    if vehicle.get("source_vehicle_status") == "T":
        time_key = _sort_time(vehicle.get("tare_datetime"))
    else:
        time_key = _sort_time(vehicle.get("gate_entry_datetime"))
    return order, time_key, vehicle.get("vehicle_no") or ""


def apply_loading_point_workload(vehicles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Queue every planned truck stop, while keeping one stop per bay.

    Primary queue position is still exposed on the vehicle row. Secondary stops are
    visible in the LP workload so downstream bays can prepare for the same truck.
    """
    queues: Dict[str, List[Dict[str, Any]]] = {lp["id"]: [] for lp in LOADING_POINTS}
    for vehicle in vehicles:
        if vehicle.get("derived_action_state") not in {"SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"}:
            continue
        route = [lp for lp in (vehicle.get("selected_loading_points") or []) if lp in queues]
        if not route and vehicle.get("recommended_loading_point") in queues:
            route = [vehicle.get("recommended_loading_point")]
        for stop_no, lp in enumerate(route, 1):
            queues[lp].append({"vehicle": vehicle, "stop_no": stop_no, "stop_count": len(route)})

    output: List[Dict[str, Any]] = []
    for lp in LOADING_POINTS:
        queue = queues[lp["id"]]
        queue.sort(key=lambda item: (
            0 if item["vehicle"].get("source_vehicle_status") == "T" else 1,
            0 if item.get("stop_no") == 1 else 1,
            _sort_time(item["vehicle"].get("tare_datetime") if item["vehicle"].get("source_vehicle_status") == "T" else item["vehicle"].get("gate_entry_datetime")),
            item["vehicle"].get("vehicle_no") or "",
        ))
        for idx, item in enumerate(queue, 1):
            vehicle = item["vehicle"]
            if item.get("stop_no") == 1 and vehicle.get("recommended_loading_point") == lp["id"]:
                vehicle["loading_point_queue_position"] = idx
                vehicle["loading_point_queue_length"] = len(queue)
        output.append({
            "loading_point": lp["id"], "name": lp["name"], "anchor_bins": lp["anchor_bins"],
            "service_zone": lp.get("service_zone") or lp.get("family") or "",
            "operating_bay": _loading_bay(lp["id"]),
            "active_vehicles": len(queue),
            "vehicles": [
                {
                    "vehicle_key": item["vehicle"]["vehicle_key"],
                    "vehicle_no": item["vehicle"].get("vehicle_no"),
                    "status": item["vehicle"].get("source_vehicle_status"),
                    "status_label": item["vehicle"].get("source_vehicle_status_label") or _status_label(item["vehicle"].get("source_vehicle_status")),
                    "position": i + 1,
                    "stop_no": item.get("stop_no"),
                    "stop_count": item.get("stop_count"),
                    "target_staging_bin": "",
                }
                for i, item in enumerate(queue)
            ],
        })
    return output


def _completed_today(vehicle: Dict[str, Any], today_ist: date) -> bool:
    if vehicle.get("source_vehicle_status") != "O":
        return False
    raw = vehicle.get("gate_out_datetime")
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST_TZ)
        return dt.astimezone(IST_TZ).date() == today_ist
    except Exception:
        return True


def _build_counters(vehicles: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    today = _now_ist().date()
    active = [v for v in vehicles if v.get("source_vehicle_status") != "O"]
    t_vehicles = [v for v in active if v.get("source_vehicle_status") == "T"]
    effective_stage_counts: Dict[str, int] = defaultdict(int)
    for vehicle in active:
        effective_stage_counts[str(vehicle.get("effective_vehicle_status") or vehicle.get("source_vehicle_status") or "")] += 1

    # Material KPIs must represent unique current stock, not the same SAP pool once
    # for every active vehicle that references it.
    unique_batches: Dict[str, Dict[str, Any]] = {}
    for vehicle in active:
        for line in vehicle.get("deliveries") or []:
            for batch in line.get("batches") or []:
                batch_id = str(batch.get("batch_id") or "")
                if batch_id:
                    unique_batches.setdefault(batch_id, batch)

    matched = fg = wip = unknown = excluded = rehandling = storage_data_issue = 0.0
    for batch in unique_batches.values():
        qty = max(0.0, float(batch.get("qty") or 0.0))
        matched += qty
        if batch.get("special_category"):
            excluded += qty
        elif batch.get("classification") == "WIP":
            wip += qty
        elif batch.get("classification") == "UNKNOWN":
            unknown += qty
        elif batch.get("classification") == "FG":
            fg += qty
            if str(batch.get("routing_assignment_method") or "") != "SERVICE_TERRITORY":
                rehandling += qty
            if batch.get("storage_bin_data_warning"):
                storage_data_issue += qty

    return {
        "vehicles_inside_plant": len(active),
        "entered_before_tare": effective_stage_counts.get("I", 0),
        "tare_complete": effective_stage_counts.get("T", 0),
        "loading_complete_pgi_pending": effective_stage_counts.get("W", 0),
        "billing_complete_security": effective_stage_counts.get("G", 0),
        "t_vehicles": len(t_vehicles),
        "t_with_loading_point": sum(1 for v in t_vehicles if v.get("recommended_loading_point")),
        "t_without_loading_point": sum(1 for v in t_vehicles if not v.get("recommended_loading_point")),
        "send_now": sum(1 for v in active if v.get("derived_action_state") == "SEND_TO_LOADING_POINT"),
        "entered_planning": sum(1 for v in active if v.get("derived_action_state") == "PLAN_LOADING_POINT"),
        "hold_for_finishing": sum(1 for v in active if v.get("derived_action_state") in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING"}),
        "shared_batch_wait": sum(1 for v in active if v.get("derived_action_state") == "HOLD_FOR_SHARED_MATERIAL"),
        "wait_total": sum(1 for v in active if v.get("derived_action_state") in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "HOLD_FOR_SHARED_MATERIAL"}),
        "review_required": sum(1 for v in active if v.get("derived_action_state") == "REVIEW_REQUIRED"),
        "blocked_or_review": sum(1 for v in active if v.get("derived_action_state") in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "HOLD_FOR_SHARED_MATERIAL", "REVIEW_REQUIRED"}),
        "pgi_pending": sum(1 for v in active if v.get("derived_action_state") == "PGI_REQUIRED"),
        "security_release": sum(1 for v in active if v.get("derived_action_state") == "SECURITY_RELEASE"),
        "completed_today": sum(1 for v in vehicles if _completed_today(v, today)),
        "active_required_qty": _round_tons(sum(float(v.get("overall_required_qty") or 0.0) for v in active)),
        "active_matched_material_weight": _round_tons(matched),
        "active_fg_weight": _round_tons(fg),
        "active_unmapped_fg_weight": 0.0,
        "active_finished_status_weight": _round_tons(fg),
        "active_rehandling_fg_weight": 0.0,
        "active_planned_plate_moves": 0,
        "active_pre_shift_count": 0,
        "active_pre_shift_weight": 0.0,
        "active_planned_load_weight": _round_tons(sum(
            float(v.get("direct_crane_weight") or v.get("plate_plan_total_qty") or 0.0) for v in active
            if v.get("derived_action_state") in {"SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"}
        )),
        "active_direct_crane_batches": sum(
            int(v.get("direct_crane_batch_count") or v.get("plate_plan_count") or 0) for v in active
            if v.get("derived_action_state") in {"SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"}
        ),
        "active_planned_truck_stops": sum(
            int(v.get("truck_stop_count") or 0) for v in active
            if v.get("derived_action_state") in {"SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"}
        ),
        "active_storage_data_issue_fg_weight": _round_tons(storage_data_issue),
        "active_wip_weight": _round_tons(wip),
        "active_unknown_status_weight": _round_tons(unknown),
        "active_blank_weight": _round_tons(unknown),
        "active_excluded_weight": _round_tons(excluded),
        "active_unique_batches": len(unique_batches),
    }


def _section_queues(vehicles: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    today = _now_ist().date()
    return {
        "immediate_action": sorted([v for v in vehicles if v.get("derived_action_state") == "SEND_TO_LOADING_POINT"], key=_vehicle_sort_key),
        "holds": sorted([v for v in vehicles if v.get("derived_action_state") in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "HOLD_FOR_SHARED_MATERIAL", "REVIEW_REQUIRED"}], key=_vehicle_sort_key),
        "planning": sorted([v for v in vehicles if v.get("derived_action_state") == "PLAN_LOADING_POINT"], key=_vehicle_sort_key),
        "pgi_pending": sorted([v for v in vehicles if v.get("derived_action_state") == "PGI_REQUIRED"], key=lambda v: -(v.get("elapsed_alert_minutes") or 0)),
        "security_release": sorted([v for v in vehicles if v.get("derived_action_state") == "SECURITY_RELEASE"], key=_vehicle_sort_key),
        "completed_today": sorted([v for v in vehicles if _completed_today(v, today)], key=lambda v: _sort_time(v.get("gate_out_datetime"), default_high=False), reverse=True),
    }


def _public_vehicle_summary(vehicle: Dict[str, Any]) -> Dict[str, Any]:
    """Return the light-weight row payload used by the live operator board.

    Full batch arrays are intentionally omitted from the 15-second snapshot and are
    available from the on-demand vehicle-detail endpoint.  This cuts the response
    from multi-megabytes to a few hundred KB on the current production-sized data.
    """
    keep = {
        "vehicle_key", "gate_entry_no", "vehicle_no", "source_vehicle_status",
        "source_vehicle_status_label", "effective_vehicle_status", "effective_vehicle_status_label",
        "source_status_values", "source_status_value_labels", "derived_action_state",
        "decision_summary", "decision_reasons", "gate_entry_datetime", "tare_datetime",
        "gross_datetime", "pgi_datetime", "gate_out_datetime", "pgi_status", "customer",
        "ship_to_party_name", "ship_city", "transporter_code", "transport_type", "loading_flag",
        "plant", "gate_wb_weight_tons", "gate_tare_weight_tons", "overall_required_qty",
        "overall_required_qty_complete", "overall_matched_material_weight", "overall_fg_weight",
        "overall_finished_status_weight", "overall_wip_weight", "overall_unknown_status_weight", "overall_blank_weight",
        "overall_excluded_weight", "overall_unmapped_fg_weight", "overall_rehandling_fg_weight",
        "overall_storage_data_issue_fg_weight", "overall_unrouted_finished_weight", "overall_shortfall", "ready",
        "recommended_loading_point", "secondary_loading_points", "selected_loading_points",
        "split_loading_required", "loading_point_distribution", "wip_loading_point_distribution",
        "routing_confidence", "batch_count", "primary_bins", "validation", "match_summary",
        "tat", "elapsed_alert_minutes", "loading_point_queue_position", "loading_point_queue_length",
        "shared_pool_allocations", "shared_pool_shortfall", "batch_reservation_status",
        "reserved_batch_count", "shared_blocking_vehicles", "shared_blocking_batch_count",
        "primary_loading_bay", "selected_bays", "truck_stop_count", "bay_loading_plan",
        "target_staging_bins", "plate_plan_count", "plate_plan_total_qty", "plate_move_count",
        "plate_move_weight", "pre_shift_count", "pre_shift_weight", "direct_crane_batch_count",
        "direct_crane_weight", "handling_mode", "truck_action", "finishing_action",
        # Created-DO integration (additive)
        "do_link_status", "do_link_issue", "do_link_label", "do_link_detail", "do_match_basis", "do_candidates",
        "do_plan_authoritative", "created_do_id", "created_do_key", "do_vehicle_number", "do_loading_date", "do_created_at",
        "do_assigned_loading_point", "do_target_bin", "do_planned_weight_t", "do_active_weight_t",
        "do_active_batch_count", "do_original_batch_count", "do_released_batch_count",
        "do_validation_status", "do_validation_label", "do_validation_detail", "do_so_numbers", "do_so_items",
        "do_customers", "do_ship_cities", "do_priority_label", "do_priority_reason", "do_consolidation_required",
        "do_finishing_moves", "do_finishing_status", "do_finishing_detail", "do_finishing_counts",
        "do_lp_differs_from_independent", "do_signature", "do_loading_point_reason",
    }
    out = {k: vehicle.get(k) for k in keep if k in vehicle}
    # The approved load is shown in full on the card (never a truncated preview).
    out["do_batches"] = list(vehicle.get("do_batches") or [])
    out["plate_plan_preview"] = [
        {k: item.get(k) for k in (
            "so_no", "so_item", "batch", "pk_mat_batch", "qty", "current_bin", "source_bay",
            "target_bay", "target_loading_point", "target_staging_bin", "move_required",
            "pre_shift_required", "handling_mode", "action"
        )}
        for item in (vehicle.get("plate_plan") or [])[:8]
    ]
    out["shared_blocking_batch_preview"] = [
        {k: item.get(k) for k in (
            "pool_key", "batch", "pk_mat_batch", "qty", "current_bin", "so_no", "so_item",
            "vehicle_key", "vehicle_no", "gate_entry_no", "priority_stage", "priority_time"
        )}
        for item in (vehicle.get("shared_blocking_batches") or [])[:8]
    ]
    selected_ids = {str(item.get("batch_id") or "") for item in (vehicle.get("plate_plan") or []) if item.get("batch_id")}
    all_material_batches: Dict[str, Dict[str, Any]] = {}
    for line in vehicle.get("deliveries") or []:
        for batch in line.get("batches") or []:
            batch_id = str(batch.get("batch_id") or "")
            if batch_id:
                all_material_batches.setdefault(batch_id, batch)
    ranked_material_batches = sorted(
        all_material_batches.values(),
        key=lambda batch: (
            0 if str(batch.get("batch_id") or "") in selected_ids else 1,
            {"FG": 0, "WIP": 1, "UNKNOWN": 2}.get(str(batch.get("classification") or ""), 3),
            -float(batch.get("qty") or 0.0),
            str(batch.get("batch") or batch.get("pk_mat_batch") or ""),
        ),
    )
    out["material_batch_count"] = len(ranked_material_batches)
    out["material_batch_preview"] = [
        {
            "batch": batch.get("batch") or "",
            "pk_mat_batch": batch.get("pk_mat_batch") or "",
            "qty": batch.get("qty"),
            "current_bin": batch.get("batch_storage_bin") or "",
            "classification": batch.get("classification") or "",
            "status": batch.get("status") or "",
            "material_status": batch.get("material_status") or "",
            "loading_point": batch.get("loading_point"),
            "operating_bay": batch.get("operating_bay") or _loading_bay(batch.get("loading_point")),
            "selected": str(batch.get("batch_id") or "") in selected_ids,
        }
        for batch in ranked_material_batches[:8]
    ]
    wip_batches: Dict[str, Dict[str, Any]] = {}
    for line in vehicle.get("deliveries") or []:
        for batch in line.get("batches") or []:
            batch_id = str(batch.get("batch_id") or "")
            if not batch_id or batch.get("classification") != "WIP" or batch.get("special_category"):
                continue
            wip_batches.setdefault(batch_id, batch)
    ranked_wip = sorted(
        wip_batches.values(),
        key=lambda batch: (
            str(batch.get("batch_storage_bin") or "ZZZ"),
            -float(batch.get("qty") or 0.0),
            str(batch.get("batch") or batch.get("pk_mat_batch") or ""),
        ),
    )
    out["wip_batch_count"] = len(ranked_wip)
    out["wip_batch_preview"] = [
        {
            "batch": batch.get("batch") or "",
            "pk_mat_batch": batch.get("pk_mat_batch") or "",
            "qty": batch.get("qty"),
            "current_bin": batch.get("batch_storage_bin") or "",
            "status": batch.get("status") or "",
        }
        for batch in ranked_wip[:8]
    ]

    out["deliveries"] = []
    for line in vehicle.get("deliveries") or []:
        out["deliveries"].append({
            k: line.get(k) for k in (
                "delivery_no", "so_no", "so_item", "required_qty", "qty_provided", "del_qty_zero",
                "match_method", "match_recovery_note", "match_found", "material_pool_key",
                "resolved_so_items", "material_candidate_so_items", "fg_weight",
                "finished_status_weight", "wip_weight", "unknown_status_weight", "blank_weight", "excluded_weight",
                "unmapped_fg_weight", "rehandling_fg_weight", "storage_data_issue_fg_weight",
                "unrouted_finished_weight", "finished_qty_sufficient", "routing_gap_only",
                "matched_material_weight", "shortfall", "ready", "matched_material_rows",
                "recommended_loading_point", "secondary_loading_points", "selected_loading_points", "selected_bays",
                "split_loading_required", "selected_plate_qty",
                "loading_point_distribution", "wip_loading_point_distribution",
                "routing_available", "routing_confidence",
            )
        })
    return out


def _compact_completed_vehicle(vehicle: Dict[str, Any]) -> Dict[str, Any]:
    return {k: vehicle.get(k) for k in (
        "vehicle_key", "vehicle_no", "gate_entry_no", "source_vehicle_status", "source_vehicle_status_label",
        "effective_vehicle_status", "effective_vehicle_status_label",
        "derived_action_state", "customer", "ship_city", "transport_type",
        "gate_entry_datetime", "tare_datetime", "gross_datetime", "pgi_datetime",
        "gate_out_datetime", "overall_required_qty", "tat",
    )}


def _matching_metrics_for_active(vehicles: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    methods: Dict[str, int] = defaultdict(int)
    missing_qty = 0
    total = 0
    for vehicle in vehicles:
        if vehicle.get("source_vehicle_status") == "O":
            continue
        for line in vehicle.get("deliveries") or []:
            total += 1
            methods[str(line.get("match_method") or "NONE")] += 1
            if line.get("required_qty") is None:
                missing_qty += 1
    direct = methods.get("SO_ITEM", 0)
    so_only = methods.get("SO_ONLY_UNIQUE_ITEM", 0)
    delivery = sum(v for k, v in methods.items() if k.startswith("DELIVERY") and k.endswith("UNIQUE"))
    material = methods.get("MATERIAL_NUMBER_UNIQUE", 0)
    ambiguous = methods.get("MATERIAL_NUMBER_AMBIGUOUS", 0)
    matched = direct + so_only + delivery + material
    return {
        "delivery_lines_total": total,
        "delivery_lines_matched_by_so_item": direct,
        "delivery_lines_matched_by_so_only": so_only,
        "delivery_lines_matched_by_delivery": delivery,
        "delivery_lines_matched_by_material_number": material,
        "delivery_lines_material_number_ambiguous": ambiguous,
        "delivery_lines_unmatched": max(0, total - matched),
        "delivery_lines_missing_qty": missing_qty,
    }


def _public_source_health(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    return {k: snapshot.get(k) for k in (
        "source_name", "state", "last_attempt_at", "last_success_at", "cache_age_seconds",
        "fetch_ok", "using_cached_snapshot", "error",
    )}


class VehicleSequencingService:
    def __init__(
        self,
        engine: Any,
        enrich_layout_bins_fn: Callable[[], List[Dict[str, Any]]],
        do_db_path_provider: Optional[Callable[[], str]] = None,
    ):
        self.store = VehicleSequencingStore(engine)
        self.do_reader = (
            dolink.CreatedDoReader(do_db_path_provider or (lambda: dolink.dispatch_state_db_path(None)))
            if dolink is not None else None
        )
        self.emailer = SMTPEmailNotifier()
        self.enrich_layout_bins_fn = enrich_layout_bins_fn
        self._snapshot_lock = threading.Lock()
        self._journey_signatures: Dict[str, str] = {}
        self._alert_signatures: Dict[str, str] = {}
        self._last_full_vehicle_by_key: Dict[str, Dict[str, Any]] = {}
        # Result-coalescing cache: many concurrent/near-simultaneous requests
        # (several widgets on one page load, several open tabs, a polling
        # refresh) used to each run the FULL pipeline — source fetch,
        # vehicle building, and SQLite persistence — one at a time behind
        # _snapshot_lock, so a short burst of requests could queue up behind
        # each other for a while even though the underlying data had not
        # changed between them. A short-lived cache of the last built
        # snapshot lets an unforced call return instantly when a very recent
        # snapshot already exists, without touching any business logic:
        # the same vehicles/alerts/journey rules run exactly as before,
        # just not needlessly re-run multiple times within the same instant.
        self._last_snapshot: Optional[Dict[str, Any]] = None
        self._last_snapshot_at: float = 0.0
        self._last_snapshot_source_key: Optional[Tuple[Any, ...]] = None

    @staticmethod
    def _journey_signature(vehicle: Dict[str, Any]) -> str:
        payload = {
            "status": vehicle.get("source_vehicle_status"),
            "effective_status": vehicle.get("effective_vehicle_status"),
            "state": vehicle.get("derived_action_state"),
            "lp": vehicle.get("recommended_loading_point"),
            "selected_lps": vehicle.get("selected_loading_points") or [],
            "selected_bays": vehicle.get("selected_bays") or [],
            "handling_mode": vehicle.get("handling_mode"),
            "plate_plan": [
                (x.get("batch"), x.get("current_bin"), x.get("target_loading_point"), x.get("handling_mode"), x.get("action"))
                for x in (vehicle.get("plate_plan") or [])
            ],
            "distribution": vehicle.get("loading_point_distribution") or {},
            "gate": vehicle.get("gate_entry_datetime"),
            "tare": vehicle.get("tare_datetime"),
            "gross": vehicle.get("gross_datetime"),
            "pgi": vehicle.get("pgi_datetime"),
            "out": vehicle.get("gate_out_datetime"),
            "required": vehicle.get("overall_required_qty"),
            "fg": vehicle.get("overall_fg_weight"),
            "wip": vehicle.get("overall_wip_weight"),
            "unmapped": vehicle.get("overall_unmapped_fg_weight"),
            "deliveries": [
                {
                    "delivery_no": line.get("delivery_no"), "so_no": line.get("so_no"), "so_item": line.get("so_item"),
                    "required_qty": line.get("required_qty"), "match_method": line.get("match_method"),
                }
                for line in vehicle.get("deliveries") or []
            ],
        }
        return hashlib.sha1(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    @staticmethod
    def _desired_alert_signature(desired: Sequence[Dict[str, Any]]) -> str:
        payload = [
            {
                "alert_id": alert.get("alert_id"),
                "severity": alert.get("severity"),
                "level": alert.get("escalation_level"),
                "state": alert.get("derived_action_state"),
                "lp": alert.get("loading_point"),
                "message": alert.get("message"),
                "details": alert.get("details") or {},
            }
            for alert in sorted(desired, key=lambda a: str(a.get("alert_id") or ""))
        ]
        return hashlib.sha1(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def get_vehicle_detail(self, vehicle_key: str) -> Optional[Dict[str, Any]]:
        key = str(vehicle_key or "")
        vehicle = self._last_full_vehicle_by_key.get(key)
        if vehicle is None:
            # Populate the in-memory detail cache on a cold process. Source-level
            # caches ensure this does not necessarily force two network downloads.
            self.build_snapshot(force=False)
            vehicle = self._last_full_vehicle_by_key.get(key)
        return dict(vehicle) if vehicle is not None else None

    def build_snapshot(self, force: bool = False) -> Dict[str, Any]:
        # If a refresh is already building and we have a last-known-good snapshot,
        # normal Waitress readers must not queue behind the long build lock.
        if not force and self._last_snapshot is not None and self._snapshot_lock.locked():
            return self._last_snapshot
        # One builder performs at most one refresh per source. Source caches prevent
        # duplicate upstream fetches; stale readers above remain non-blocking.
        with self._snapshot_lock:
            if not force and self._last_snapshot is not None:
                age = time.monotonic() - self._last_snapshot_at
                if age < VEHICLE_SNAPSHOT_COALESCE_SECONDS:
                    # A burst of near-simultaneous unforced requests (multiple
                    # widgets on one page load, several open tabs, a fast
                    # polling refresh) reuses the just-built snapshot instead
                    # of each one separately re-fetching, re-computing, and
                    # re-attempting SQLite persistence writes for the exact
                    # same underlying data.
                    return self._last_snapshot

            source_fetch_started = time.monotonic()
            # Gate Entry remains live: always ask its own freshness-aware
            # source first.  The material source is wholly represented by the
            # monotonic Yard source_version, so avoid cloning/re-indexing every
            # material row when neither input changed since the last snapshot.
            gate = gate_source.fetch_gate_snapshot(force=force)
            gate_finished = time.monotonic()
            gate_sig = hashlib.sha1(json.dumps(gate.get("rows") or [], sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()
            material_version = yard_google_sheets.get_source_version()
            # Created DOs change independently of Gate/Material: include their state in the
            # cache key.  The read is TTL-cached, time-limited and failure isolated.
            do_data = None
            if self.do_reader is not None:
                try:
                    do_data = self.do_reader.load(force=force)
                except Exception as exc:  # pragma: no cover - reader never raises by design
                    LOG.warning("Created DO reader failed: %s", exc)
                    do_data = None
            do_signature = (do_data or {}).get("signature") or "NO_DO_READER"
            source_key = (gate_sig, material_version, do_signature)
            if not force and self._last_snapshot is not None and self._last_snapshot_source_key == source_key:
                LOG.debug(
                    "PERF vehicle_sequencing cache_hit gate_fetch=%.3fs total=%.3fs",
                    gate_finished - source_fetch_started, time.monotonic() - source_fetch_started,
                )
                return self._last_snapshot

            material = fetch_material_snapshot(force=force)
            source_fetch_elapsed_ms = int(round((time.monotonic() - source_fetch_started) * 1000.0))
            LOG.info(
                "PERF vehicle_sequencing cache_build gate_fetch=%.3fs material_fetch=%.3fs source_total=%.3fs",
                gate_finished - source_fetch_started, time.monotonic() - gate_finished,
                time.monotonic() - source_fetch_started,
            )

            now_iso = _iso_utc()
            persistence_errors: List[Dict[str, str]] = []
            persistence_writes = {"journeys": 0, "alerts": 0, "resolve_absent": 0}

            def persistence_failed(operation: str, exc: Exception) -> None:
                message = str(exc)
                persistence_errors.append({"operation": operation, "error": message})
                LOG.exception("Vehicle Sequencing persistence operation failed (%s): %s", operation, exc)

            try:
                layout_rows = self.enrich_layout_bins_fn() or []
            except Exception as exc:
                LOG.warning("Vehicle Sequencing yard layout enrichment failed: %s", exc)
                layout_rows = []

            if not gate.get("ok"):
                completed_history: List[Dict[str, Any]] = []
                persisted_alerts: List[Dict[str, Any]] = []
                if self.store.enabled:
                    try:
                        completed_history = [
                            _compact_completed_vehicle(v)
                            for v in self.store.get_completed_today(_now_ist().date().isoformat())
                        ]
                    except Exception as exc:
                        persistence_failed("get_completed_today_without_gate", exc)
                    try:
                        persisted_alerts = self.store.get_active_alerts()
                    except Exception as exc:
                        persistence_failed("get_active_alerts_without_gate", exc)

                empty_queues = {k: [] for k in ("immediate_action", "holds", "planning", "pgi_pending", "security_release", "completed_today")}
                empty_queues["completed_today"] = completed_history
                result = {
                    "ok": False,
                    "version": VEH_SEQ_VERSION,
                    "generated_at": now_iso,
                    "payload_mode": "operator_summary_v7_status_fg_wip",
                    "vehicles": [],
                    "queues": empty_queues,
                    "counters": {
                        "vehicles_inside_plant": 0, "entered_before_tare": 0, "tare_complete": 0,
                        "loading_complete_pgi_pending": 0, "billing_complete_security": 0,
                        "t_vehicles": 0, "t_with_loading_point": 0,
                        "t_without_loading_point": 0, "send_now": 0, "entered_planning": 0,
                        "hold_for_finishing": 0, "shared_batch_wait": 0, "wait_total": 0, "review_required": 0, "blocked_or_review": 0,
                        "pgi_pending": 0, "security_release": 0, "completed_today": len(completed_history),
                        "active_required_qty": 0.0, "active_matched_material_weight": 0.0,
                        "active_fg_weight": 0.0, "active_unmapped_fg_weight": 0.0,
                        "active_finished_status_weight": 0.0, "active_rehandling_fg_weight": 0.0,
                        "active_storage_data_issue_fg_weight": 0.0, "active_wip_weight": 0.0,
                        "active_unknown_status_weight": 0.0, "active_blank_weight": 0.0, "active_excluded_weight": 0.0,
                    },
                    "active_alerts": persisted_alerts,
                    "awaiting_gate_entry_dos": [],
                    "do_integration": {"state": "UNVERIFIED", "error": "Gate Entry data unavailable; DO matching not attempted."},
                    "journey_stage_legend": STATUS_LABELS,
                    "loading_point_workload": apply_loading_point_workload([]),
                    "source_health": {"gate": _public_source_health(gate), "material": _public_source_health(material)},
                    "persistence_health": {"ok": not persistence_errors, "errors": persistence_errors[:20], **self.store.write_metrics()},
                    "matching_health": {},
                    "debug": {
                        "source_errors": [x for x in (gate.get("error"), material.get("error")) if x],
                        "persistence_errors": persistence_errors[:20],
                    },
                    "error": gate.get("error") or "No valid Gate Entry snapshot is available.",
                }
                self._last_snapshot = result
                self._last_snapshot_at = time.monotonic()
                self._last_snapshot_source_key = source_key
                return result

            vehicles, build_debug = build_real_vehicles(
                gate.get("rows") or [],
                material.get("lookup") or {},
                material.get("delivery_lookup") or {},
                layout_rows,
                material.get("rows") or [],
            )
            do_overlay = apply_created_do_links(vehicles, do_data, material.get("rows") or [])
            shared_debug = apply_shared_pool_demand_guard(vehicles, reserved_preseed=do_overlay.get("seed") or None)
            vehicles.sort(key=_vehicle_sort_key)
            workload = apply_loading_point_workload(vehicles)
            self._last_full_vehicle_by_key = {str(v.get("vehicle_key") or ""): v for v in vehicles}

            # Only an actual fresh Gate fetch can prove that a journey disappeared.
            if gate.get("fetch_ok") and gate.get("fetch_attempted") and self.store.enabled:
                try:
                    active_keys = [v["vehicle_key"] for v in vehicles]
                    self.store.resolve_alerts_for_absent_vehicles(active_keys, now_iso)
                    persistence_writes["resolve_absent"] += 1
                    current = set(active_keys)
                    self._journey_signatures = {k: v for k, v in self._journey_signatures.items() if k in current}
                    self._alert_signatures = {k: v for k, v in self._alert_signatures.items() if k in current}
                except Exception as exc:
                    persistence_failed("resolve_absent_vehicle_alerts", exc)

            desired_by_vehicle: Dict[str, List[Dict[str, Any]]] = {}
            fallback_alerts: List[Dict[str, Any]] = []

            for vehicle in vehicles:
                vehicle_key = str(vehicle.get("vehicle_key") or "")
                desired = build_desired_alerts(vehicle)
                desired_by_vehicle[vehicle_key] = desired

                # Persist only when the meaningful journey snapshot changes.  The old
                # version wrote all ~170 journeys every 15 seconds, most of them O.
                if gate.get("fetch_ok") and self.store.enabled:
                    journey_sig = self._journey_signature(vehicle)
                    if self._journey_signatures.get(vehicle_key) != journey_sig:
                        try:
                            self.store.sync_journey(vehicle, now_iso)
                            self._journey_signatures[vehicle_key] = journey_sig
                            persistence_writes["journeys"] += 1
                        except Exception as exc:
                            persistence_failed(f"sync_journey:{vehicle_key}", exc)

                status = vehicle.get("source_vehicle_status")
                can_sync_alerts = bool(gate.get("fetch_ok")) and (
                    bool(material.get("fetch_ok")) or status in {"W", "G", "O"}
                )
                if self.store.enabled and can_sync_alerts:
                    alert_sig = self._desired_alert_signature(desired)
                    if self._alert_signatures.get(vehicle_key) != alert_sig:
                        try:
                            self.store.sync_alerts(vehicle, desired, now_iso, self.emailer)
                            self._alert_signatures[vehicle_key] = alert_sig
                            persistence_writes["alerts"] += 1
                        except Exception as exc:
                            persistence_failed(f"sync_alerts:{vehicle_key}", exc)
                            fallback_alerts.extend(dict(a) for a in desired)
                elif not self.store.enabled:
                    fallback_alerts.extend(dict(a) for a in desired)

            if self.store.enabled:
                try:
                    active_alerts = self.store.get_active_alerts()
                except Exception as exc:
                    persistence_failed("get_active_alerts", exc)
                    active_alerts = fallback_alerts or [a for alerts in desired_by_vehicle.values() for a in alerts]
            else:
                active_alerts = fallback_alerts

            alert_by_vehicle: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for alert in active_alerts:
                alert_by_vehicle[str(alert.get("vehicle_key") or "")].append(alert)
            # If persistence failed for one vehicle, keep the live desired alert on screen.
            for alert in fallback_alerts:
                key = str(alert.get("vehicle_key") or "")
                if not any(existing.get("alert_id") == alert.get("alert_id") for existing in alert_by_vehicle[key]):
                    alert_by_vehicle[key].append(alert)
            for vehicle in vehicles:
                vehicle["active_alerts"] = alert_by_vehicle.get(str(vehicle.get("vehicle_key") or ""), [])

            internal_queues = _section_queues(vehicles)
            counters = _build_counters(vehicles)
            # Current Gate rows are the current truth. SQLite history is used only as
            # fallback when Gate itself is unavailable, never to inflate a live KPI.
            counters["completed_today"] = len(internal_queues["completed_today"])
            _active_for_do = [v for v in vehicles if v.get("source_vehicle_status") != "O"]
            counters.update({
                "do_awaiting_gate_entry": len(do_overlay.get("awaiting") or []),
                "do_linked": sum(1 for v in _active_for_do if v.get("do_link_status") == "LINKED"),
                "do_match_review": sum(1 for v in _active_for_do if v.get("do_link_status") in {"MULTIPLE", "REVIEW", "RESTORED"}),
                "do_not_found": sum(1 for v in _active_for_do if v.get("do_link_status") == "NOT_FOUND"),
                "do_integration_state": (do_overlay.get("integration") or {}).get("state"),
            })

            active_matching = _matching_metrics_for_active(vehicles)
            gate_debug = gate.get("debug") or {}
            material_debug = material.get("debug") or {}
            gate_fields = set(gate_debug.get("matched_fields") or [])
            t_total = int(counters.get("t_vehicles") or 0)
            t_with_lp = int(counters.get("t_with_loading_point") or 0)
            matching_health = {
                "scope": "ACTIVE_JOURNEYS_ONLY",
                "t_route_coverage_pct": round((100.0 * t_with_lp / t_total), 1) if t_total else 100.0,
                "t_vehicles": t_total,
                "t_with_loading_point": t_with_lp,
                "t_without_loading_point": int(counters.get("t_without_loading_point") or 0),
                "gate_has_delivery_qty": "del_qty" in gate_fields,
                "gate_has_so_no": "so_no" in gate_fields,
                "gate_has_so_item": "so_item" in gate_fields,
                "gate_has_delivery_no": "delivery_no" in gate_fields,
                "gate_has_material_number": "material_number" in gate_fields,
                "gate_has_wb_weight": "wb_weight" in gate_fields,
                "gate_has_tare_weight": "tare_weight" in gate_fields,
                "sap_has_delivery_mapping": int(material_debug.get("material_rows_with_delivery") or 0) > 0,
                **active_matching,
            }

            public_vehicles = [
                _public_vehicle_summary(v) for v in vehicles if v.get("source_vehicle_status") != "O"
            ]
            public_queues = {
                "immediate_action": [v.get("vehicle_key") for v in internal_queues["immediate_action"]],
                "holds": [v.get("vehicle_key") for v in internal_queues["holds"]],
                "planning": [v.get("vehicle_key") for v in internal_queues["planning"]],
                "pgi_pending": [v.get("vehicle_key") for v in internal_queues["pgi_pending"]],
                "security_release": [v.get("vehicle_key") for v in internal_queues["security_release"]],
                "completed_today": [_compact_completed_vehicle(v) for v in internal_queues["completed_today"]],
            }

            debug = {
                **gate_debug,
                **material_debug,
                **build_debug,
                **shared_debug,
                "active_matching": active_matching,
                "alerts_active": len(active_alerts),
                "do_integration": do_overlay.get("integration") or {},
                "all_gate_journeys": len(vehicles),
                "response_active_vehicles": len(public_vehicles),
                "completed_today_live_gate": len(public_queues["completed_today"]),
                "persistence_writes_this_snapshot": persistence_writes,
                "source_last_refresh": {
                    "gate": gate.get("last_success_at"), "material": material.get("last_success_at"),
                },
                "cache_age": {
                    "gate_seconds": gate.get("cache_age_seconds"), "material_seconds": material.get("cache_age_seconds"),
                },
                "source_errors": [x for x in (gate.get("error"), material.get("error")) if x],
                "persistence_errors": persistence_errors[:20],
                "source_fetch_elapsed_ms": source_fetch_elapsed_ms,
                "weight_tolerance_tons": WEIGHT_TOLERANCE_TONS,
                "pgi_thresholds_minutes": [0, PGI_REMINDER_MINUTES, PGI_ESCALATION_MINUTES, PGI_CRITICAL_MINUTES],
                "t_wait_escalation_minutes": T_WAIT_ESCALATION_MINUTES,
                "lp_service_territories": {lp["id"]: lp.get("service_zone") for lp in LOADING_POINTS},
            }
            result = {
                "ok": True,
                "version": VEH_SEQ_VERSION,
                "generated_at": now_iso,
                "payload_mode": "operator_summary_v7_status_fg_wip",
                "counters": counters,
                "vehicles": public_vehicles,
                "queues": public_queues,
                "active_alerts": active_alerts,
                "awaiting_gate_entry_dos": do_overlay.get("awaiting") or [],
                "do_integration": do_overlay.get("integration") or {},
                "journey_stage_legend": STATUS_LABELS,
                "loading_point_workload": workload,
                "source_health": {"gate": _public_source_health(gate), "material": _public_source_health(material)},
                "persistence_health": {"ok": not persistence_errors, "errors": persistence_errors[:20], **self.store.write_metrics()},
                "matching_health": matching_health,
                "debug": debug,
            }
            self._last_snapshot = result
            self._last_snapshot_at = time.monotonic()
            self._last_snapshot_source_key = source_key
            return result


# -----------------------------------------------------------------------------
# Flask registration
# -----------------------------------------------------------------------------

def register_vehicle_sequencing_api(
    app: Any,
    get_active_bin_entries_fn: Optional[Callable[[], Any]] = None,
    enrich_layout_bins_fn: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    engine: Any = None,
):
    """Register Vehicle Sequencing routes inside the existing Flask application."""
    del get_active_bin_entries_fn  # Current truth is the live SAP Sheet, not DB inventory.
    layout_provider = enrich_layout_bins_fn or (lambda: [])
    service = VehicleSequencingService(
        engine=engine, enrich_layout_bins_fn=layout_provider,
        do_db_path_provider=(lambda: dolink.dispatch_state_db_path(app)) if dolink is not None else None,
    )

    @app.get("/api/vehicle_sequencing")
    def api_vehicle_sequencing():
        force = _truthy(request.args.get("force"))
        try:
            return jsonify(service.build_snapshot(force=force))
        except Exception as exc:
            LOG.exception("Vehicle Sequencing snapshot failed")
            return jsonify({"ok": False, "error": str(exc), "version": VEH_SEQ_VERSION}), 500

    @app.get("/api/vehicle_sequencing/live/snapshot")
    def api_vehicle_live_snapshot():
        force = _truthy(request.args.get("force"))
        try:
            return jsonify(service.build_snapshot(force=force))
        except Exception as exc:
            LOG.exception("Vehicle Sequencing live snapshot failed")
            return jsonify({"ok": False, "error": str(exc), "version": VEH_SEQ_VERSION}), 500

    @app.get("/api/vehicle_sequencing/live/status")
    def api_vehicle_live_status():
        gate = gate_source.fetch_gate_snapshot(force=False)
        material = fetch_material_snapshot(force=False)
        return jsonify({
            "ok": bool(gate.get("rows")),
            "version": VEH_SEQ_VERSION,
            "source_health": {"gate": _public_source_health(gate), "material": _public_source_health(material)},
        })

    @app.post("/api/vehicle_sequencing/live/reimport")
    @app.post("/api/vehicle_sequencing/refresh")
    def api_vehicle_force_refresh():
        try:
            return jsonify(service.build_snapshot(force=True))
        except Exception as exc:
            LOG.exception("Vehicle Sequencing force refresh failed")
            return jsonify({"ok": False, "error": str(exc), "version": VEH_SEQ_VERSION}), 500

    @app.post("/api/vehicle_sequencing/live/upload")
    def api_vehicle_live_upload_disabled():
        return jsonify({
            "ok": False,
            "error": "Manual workbook upload cannot replace the authoritative live Gate Entry Google Sheet.",
            "source_mode": "google_sheets",
        }), 409

    @app.get("/api/vehicle_sequencing/live/sheets")
    def api_vehicle_live_sheets_compat():
        return jsonify({"ok": True, "sheets": [], "source_mode": "google_sheets", "note": "The live published CSV has no workbook date tabs."})

    @app.get("/api/vehicle_sequencing/live/sheet/<sheet_date>")
    def api_vehicle_live_sheet_compat(sheet_date: str):
        del sheet_date
        snap = service.build_snapshot(force=False)
        return jsonify({"ok": snap.get("ok", False), "rows": snap.get("vehicles", []), "source_mode": "google_sheets"})

    @app.get("/api/vehicle_sequencing/live/sla-board")
    def api_vehicle_sla_board_compat():
        """Compatibility view for older clients; backed by the compact active table."""
        snap = service.build_snapshot(force=False)
        vehicles = snap.get("vehicles") or []
        return jsonify({
            "ok": snap.get("ok", False),
            "sla_board": [v for v in vehicles if v.get("derived_action_state") in {"SEND_TO_LOADING_POINT", "PLAN_LOADING_POINT"}],
            "detained_board": [v for v in vehicles if v.get("derived_action_state") in {"HOLD_FOR_FINISHING", "URGENT_HOLD_FOR_FINISHING", "HOLD_FOR_SHARED_MATERIAL", "REVIEW_REQUIRED"}],
            "source_health": snap.get("source_health"),
        })

    @app.get("/api/vehicle_sequencing/live/ready-plates")
    def api_vehicle_ready_plates_compat():
        """Compatibility drill-down returning eligible matched batches, not hypothetical stock."""
        customer = _clean(request.args.get("customer"))
        snap = service.build_snapshot(force=False)
        plates: List[Dict[str, Any]] = []
        for vehicle in service._last_full_vehicle_by_key.values():
            if vehicle.get("source_vehicle_status") == "O":
                continue
            if customer and customer.lower() not in _clean(vehicle.get("customer")).lower():
                continue
            for line in vehicle.get("deliveries") or []:
                for batch in line.get("batches") or []:
                    if batch.get("eligible_for_loading"):
                        plates.append({
                            "plate_id": batch.get("pk_mat_batch") or batch.get("batch"),
                            "batch": batch.get("batch"), "pk_mat_batch": batch.get("pk_mat_batch"),
                            "material_number": batch.get("material_number"), "bin": batch.get("batch_storage_bin"),
                            "weight": batch.get("qty"), "loading_point": batch.get("loading_point"),
                            "status": batch.get("status"), "material_status": batch.get("material_status"), "classification": batch.get("classification"),
                            "vehicle_no": vehicle.get("vehicle_no"), "delivery_no": line.get("delivery_no"),
                            "so_no": line.get("so_no"), "so_item": line.get("so_item"),
                        })
        try:
            limit = max(1, min(200, int(request.args.get("limit", "50"))))
        except Exception:
            limit = 50
        return jsonify({"ok": snap.get("ok", False), "plates": plates[:limit], "count": min(len(plates), limit)})

    @app.get("/api/vehicle_sequencing/locks")
    def api_vehicle_locks_compat():
        return jsonify({
            "ok": True, "count": 0, "locks": [],
            "deprecated": True,
            "note": "Plate reservation locks are retired because Vehicle Sequencing now routes actual Gate Entry vehicles.",
        })

    @app.post("/api/vehicle_sequencing/lock")
    @app.post("/api/vehicle_sequencing/release")
    def api_vehicle_lock_write_compat():
        return jsonify({
            "ok": False, "deprecated": True,
            "error": "Hypothetical plate-assignment locks are not used by the real-vehicle sequencing workflow.",
        }), 409

    @app.get("/api/vehicle_sequencing/vehicle/<path:vehicle_key>/details")
    def api_vehicle_detail(vehicle_key: str):
        try:
            vehicle = service.get_vehicle_detail(vehicle_key)
        except Exception as exc:
            LOG.exception("Vehicle Sequencing detail lookup failed for %s: %s", vehicle_key, exc)
            return jsonify({"ok": False, "error": "Vehicle detail is temporarily unavailable."}), 503
        if vehicle is None:
            return jsonify({"ok": False, "error": "Vehicle journey not found in the current Gate snapshot."}), 404
        return jsonify({"ok": True, "vehicle": vehicle, "generated_at": _iso_utc()})

    @app.get("/api/vehicle_sequencing/alerts")
    def api_vehicle_alerts():
        try:
            return jsonify({"ok": True, "alerts": service.store.get_active_alerts() if service.store.enabled else []})
        except Exception as exc:
            LOG.exception("Vehicle Sequencing alert list persistence failed: %s", exc)
            return jsonify({"ok": False, "alerts": [], "error": "Alert persistence is temporarily unavailable."}), 503

    @app.post("/api/vehicle_sequencing/alerts/<alert_id>/ack")
    def api_vehicle_alert_ack(alert_id: str):
        body = request.get_json(silent=True) or {}
        who = _clean(body.get("acknowledged_by"))
        if not who:
            who = _clean(session.get("user_id")) or _clean(session.get("username")) or (request.remote_addr or "user")
        try:
            result = service.store.acknowledge_alert(alert_id, who)
        except Exception as exc:
            LOG.exception("Vehicle Sequencing alert acknowledgement persistence failed for %s: %s", alert_id, exc)
            return jsonify({"ok": False, "error": "Alert persistence is temporarily unavailable. Please retry."}), 503
        if result is None:
            return jsonify({"ok": False, "error": "Alert not found or alert persistence is unavailable."}), 404
        return jsonify({"ok": True, "alert": result})

    return service
