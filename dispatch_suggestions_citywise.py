# dispatch_suggestions_citywise.py
from __future__ import annotations

import os
import csv
import io
import time
import math
import re
import threading
import copy
import logging
from collections import defaultdict, OrderedDict
from functools import lru_cache, wraps
from typing import Callable, Dict, List, Tuple, Any, Optional

from flask import jsonify, request

import yard_google_sheets

LOG = logging.getLogger(__name__)

# --- Physical truck capacities and operating bands (tons) ---
# Legacy / automatic Dispatch planning still recognizes the historical 32 T and 40 T
# vehicle bands below.  The NEW user-controlled Quick-SO and uploaded-plan builders do
# not force either class: the operator types the actual required truck weight and the
# optimizer accepts one whole-batch load inside +/- 1.00 T of that requested target.
# These manual builders never create NTL; if no valid whole-batch combination exists,
# the UI asks the operator to add another compatible SO or change the requested weight.
CAPS = (40.0, 32.0)
MIN_CAP = 32.0
MIN_LOAD_TONS = 31.00
MAX_LOAD_TONS = 41.00
TRUCK_LOAD_BANDS = {
    32.0: (31.00, 33.00),
    40.0: (39.00, 41.00),
}
USER_SELECTED_TOLERANCE_TONS = 1.00

# --- Dispatch consolidation rule ---
# One truck load has one target loading bin. Selected batches may now come from
# different yard bays when every other dispatch boundary matches. Every selected
# batch outside the target bin is surfaced as a Finishing move so the truck load
# can be consolidated. One-Bin Ready remains the first operating preference.

# --- Google Sheet CSV API (shared live yard source) ---
GOOGLE_SHEET_CSV_URL = os.environ.get(
    "YARD_SHEET_CSV_URL",
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl/pub?output=csv",
).strip()
CSV_CACHE_SECONDS = 60  # kept only for backward-compat display; caching is now source_version-keyed
_SHEET_CACHE = {
    "source_version": None,   # yard_google_sheets source_version these normalized rows represent
    "fetched_at": 0.0,        # diagnostics only
    "rows": [],
    "error": None,
}
_sheet_cache_lock = threading.Lock()

# Derived, version-keyed cache of the fully built assigned_bins structure
# (normalized rows -> _row_to_dispatch_item -> grouped by bin -> stack
# annotated). This is the expensive ~7,000-row conversion the continuation
# fix is meant to stop repeating on every ordinary Dispatch request.
#
# IMPORTANT: the dict/lists/item-dicts held here are SHARED across every
# caller and every request for as long as the source_version doesn't
# change. They must be treated as READ-ONLY. Callers that need to add or
# change fields on an item (plan_authorized, plan_row_id, handling_action,
# target_loading_bin, suggested_loading_point, ...) must go through
# _get_dispatch_assigned_bins() below, which hands back a fresh per-item
# copy, never this canonical structure directly.
_DISPATCH_SOURCE_CACHE: dict = {
    "source_version": None,
    "assigned_bins": None,
}
_dispatch_source_cache_lock = threading.Lock()
_dispatch_source_build_lock = threading.Lock()

# Completed suggestion payloads are expensive to calculate. Keep a small,
# source-version-aware LRU so repeated dashboard/API requests are cheap and
# arbitrary max_units values cannot grow memory without bound.
_suggestion_payload_cache = OrderedDict()
_suggestion_payload_cache_lock = threading.Lock()
_suggestion_payload_build_lock = threading.Lock()
_SUGGESTION_PAYLOAD_CACHE_MAX = 8

# FI / Payment values are retained in the payload for traceability and display only.
# They are NOT dispatch-eligibility gates.  Operations confirmed on 18-Sep-2026 that
# the dated Dispatch plan should not be restricted by FI Status or Payment Status.
# Keep these normalisers/constants for backward compatibility with any external caller
# that may still import them; the planning logic below does not use them as filters.
def _norm_fi(v: Any) -> str:
    s = _as_str(v).lower()
    s = " ".join(s.split())
    s = s.replace("released (2)", "released(2)")
    s = s.replace("fi released (2)", "fi released(2)")
    return s

FI_ALLOWED_NORM = {"fi released", "fi released(2)"}
PAYMENT_EXCLUDED_NORM = {"", "blank status", "lc expired", "no lc"}

# Vehicle dimensional classification requested by Operations.
NORMAL_MAX_LENGTH_M = 12.15
NORMAL_MAX_WIDTH_M = 2.50

# Quick SO Dispatch uses only the two approved physical plate product types from
# live Google Sheet BATCH-V_PDTYPE. This rule is intentionally scoped to the new
# quick SO workflow so the existing dated-plan behaviour is not changed.
QUICK_SO_ALLOWED_PDTYPES = {"PLATE", "CTL PLATE"}


def _as_str(v) -> str:
    if v is None:
        return ""
    return str(v).strip()


def _as_float(v) -> float:
    try:
        s = _as_str(v).replace(",", "")
        return float(s) if s else 0.0
    except Exception:
        return 0.0


def _norm_payment_status(v: Any) -> str:
    return " ".join(_as_str(v).lower().split())


def _norm_pdtype(v: Any) -> str:
    return " ".join(_as_str(v).upper().split())


def _is_quick_so_plate_type(item: dict) -> bool:
    """Return True for physical Plate / CTL Plate rows used by Quick Dispatch.

    Prefer the raw live ``BATCH-V_PDTYPE`` value when it is populated, but do not
    drop genuine plate rows merely because that SAP field is blank or published in
    a non-standard form.  ``_row_to_dispatch_item`` already derives the canonical
    physical type from PK_Mat_batch / Material Number, so a canonical ``Plate`` row
    is a safe fallback.  Coil rows remain excluded.
    """
    raw = item.get("BATCH-V_PDTYPE") or item.get("product_type")
    if _norm_pdtype(raw) in QUICK_SO_ALLOWED_PDTYPES:
        return True
    if _norm_pdtype(item.get("type")) == "PLATE":
        return True
    pk = _as_str(item.get("PK_Mat_batch")).upper()
    material = _as_str(item.get("material_number")).upper()
    return pk.startswith("PL") or material.startswith("PL")




def quick_material_identity(item: dict) -> str:
    """Stable physical-row identity for Quick Dispatch reservation matching.

    Batch alone is NOT globally unique in the live SAP export.  The same visible Batch
    can legitimately occur under another SO/SO_ITEM, so Created-DO reservation must use
    the commercial/material row identity rather than reserving every row that happens to
    share the same Batch text.
    """
    return "|".join([
        _as_str(item.get("plate_id") or item.get("item_id") or item.get("Batch") or item.get("batch")).upper(),
        _norm_so_no(item.get("SO_No") or item.get("so_no")),
        _norm_so_item(item.get("SO_ITEM") or item.get("so_item")),
        _norm_bin(item.get("bin") or item.get("Batch Storage Bin")),
        f"{max(0.0, _as_float(item.get('weight') if item.get('weight') is not None else item.get('Qty'))):.3f}",
    ])


def _quick_reserved(item: dict, reserved_material_ids: Optional[set[str]] = None) -> bool:
    reserved = {str(x).strip().upper() for x in (reserved_material_ids or set()) if str(x).strip()}
    if not reserved:
        return False
    ident = quick_material_identity(item).upper()
    if ident in reserved or ("I:" + ident) in reserved:
        return True
    # Backward compatibility for external/older callers that still pass a raw Batch id.
    batch = _as_str(item.get("plate_id") or item.get("item_id") or item.get("Batch") or item.get("batch")).upper()
    return bool(batch and (("B:" + batch) in reserved or batch in reserved))


def _quick_material_classification(
    item: dict,
    *,
    reserved_material_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Classify one live row exactly once for every Quick Dispatch consumer.

    The same result drives the SO catalogue, customer totals, diagnostics and optimizer.
    FI and Payment are intentionally informational only.  Ship-to City is the sole
    destination authority; Sold-to city / CustomerCity can never make a row eligible.
    """
    weight = max(0.0, _as_float(item.get("weight") if item.get("weight") is not None else item.get("Qty")))
    status = _as_str(item.get("status") if item.get("status") is not None else item.get("Status")).upper()
    so_no = _norm_so_no(item.get("SO_No") or item.get("so_no"))
    batch = _as_str(item.get("plate_id") or item.get("item_id") or item.get("Batch") or item.get("batch"))
    bin_code = _norm_bin(item.get("bin") or item.get("Batch Storage Bin"))
    ship_city = _as_str(item.get("ship_to_party_city") or item.get("Ship to party City"))
    mvt = _as_str(item.get("MVT"))

    checks = [
        (status == "FG", "STATUS_NOT_FG", "Status is not FG"),
        (weight > 0.0, "NON_POSITIVE_QTY", "Qty is zero/blank"),
        (bool(so_no), "MISSING_SO", "SO No is missing"),
        (bool(batch), "MISSING_BATCH", "Batch is missing"),
        (not _is_removed_mvt(mvt), "DISPATCHED_MVT", "MVT is 601/641"),
        (bool(bin_code), "NO_PHYSICAL_BIN", "Batch Storage Bin is missing"),
        (_is_quick_so_plate_type(item), "NON_PLATE", "Material is not Plate/CTL Plate"),
        (bool(ship_city), "MISSING_SHIP_TO_CITY", "Ship to party City is missing"),
    ]
    for ok, code, reason in checks:
        if not ok:
            return {"eligible": False, "code": code, "reason": reason, "weight": weight}
    if _quick_reserved(item, reserved_material_ids):
        return {"eligible": False, "code": "RESERVED", "reason": "Already committed to an active Created DO", "weight": weight}
    return {"eligible": True, "code": "AVAILABLE", "reason": "", "weight": weight}


def _row_to_quick_probe(row: dict, index: int) -> dict:
    """Translate a raw normalized Google row without prematurely dropping exclusions.

    Unlike ``_row_to_dispatch_item`` this keeps MVT 601/641 and missing-bin rows so the
    diagnostics can explain exactly why live FG is not available to Quick Dispatch.
    """
    pk_mat_batch = _sheet_get(row, "PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH")
    batch = _sheet_get(row, "Batch", "Batch No", "BATCH")
    material_number = _sheet_get(row, "Material Number", "Material", "Material No")
    product_type = _sheet_get(row, "BATCH-V_PDTYPE", "Object", "Product Type")
    so_no = _sheet_get(row, "SO No", "SO_NO", "Sales Order", "Sales Order No", "SalesOrder")
    so_item = _sheet_get(row, "SO_ITEM", "SO Item", "Sales Order Item", "SalesOrderItem")
    sold_to_name = _sheet_get(row, "Sold to party Name", "Sold To Party Name", "CustomerName")
    ship_to_name = _sheet_get(row, "Ship to party Name", "Ship To Party Name")
    sold_to_party = _sheet_get(row, "Sold to party", "Sold To Party", "Sold-to party")
    ship_to_party = _sheet_get(row, "Ship to party", "Ship To Party", "Ship-to party")
    ship_to_city = _sheet_get(row, "Ship to party City", "Ship To Party City")
    bin_code = _norm_bin(_sheet_get(row, "Batch Storage Bin", "BinNo", "Storage Bin", "Bin"))
    plate_id = batch or pk_mat_batch or material_number or f"ROW-{index + 1}"
    return {
        "plate_id": plate_id, "item_id": plate_id, "PK_Mat_batch": pk_mat_batch,
        "material_number": material_number, "SO_No": so_no, "so_no": so_no,
        "SO_ITEM": so_item, "so_item": so_item, "type": _sheet_item_type(row),
        "BATCH-V_PDTYPE": product_type, "product_type": product_type, "bin": bin_code,
        "weight": _as_float(_sheet_get(row, "Qty", "Quantity", "Weight")),
        "status": _sheet_get(row, "Status", "STATUS").upper(),
        "CustomerCity": ship_to_city,
        "customer": sold_to_name or ship_to_name,
        "sold_to_party_name": sold_to_name, "ship_to_party_name": ship_to_name,
        "ship_to_party_city": ship_to_city, "sold_to_party": sold_to_party,
        "ship_to_party": ship_to_party, "MVT": _sheet_get(row, "MVT"),
        "seq": index,
    }

def _dimension_meters(v: Any) -> Optional[float]:
    """Normalize SAP plate length/width to metres for Normal/ODC classification.

    SAP BATCH-V_LENGTH / BATCH-V_WIDTH are commonly published in millimetres.
    Values already expressed in metres are also accepted.  A value above 100 is
    therefore treated as millimetres; smaller positive values are treated as metres.
    """
    n = _as_float(v)
    if n <= 0:
        return None
    return n / 1000.0 if n > 100.0 else n


def _batch_dimension_class(length: Any, width: Any) -> str:
    length_m = _dimension_meters(length)
    width_m = _dimension_meters(width)
    if (length_m is not None and length_m > NORMAL_MAX_LENGTH_M + 1e-9) or (
        width_m is not None and width_m > NORMAL_MAX_WIDTH_M + 1e-9
    ):
        return "ODC"
    return "Normal"


def _truck_band(nominal_tons: Any) -> Tuple[float, float]:
    """Return the approved physical min/max for one nominal truck class."""
    nominal = float(nominal_tons or 0.0)
    return TRUCK_LOAD_BANDS.get(nominal, (0.0, 0.0))


def truck_class_for_weight(weight: Any) -> float:
    """Return 32 or 40 only when the actual load is inside its approved band."""
    w = max(0.0, _as_float(weight))
    for nominal in (32.0, 40.0):
        low, high = TRUCK_LOAD_BANDS[nominal]
        if low - 1e-9 <= w <= high + 1e-9:
            return nominal
    return 0.0


def is_dispatchable_truck_weight(weight: Any) -> bool:
    return truck_class_for_weight(weight) > 0.0


def allowed_max_for_class(nominal_tons: Any) -> float:
    return _truck_band(nominal_tons)[1]


def allowed_min_for_class(nominal_tons: Any) -> float:
    return _truck_band(nominal_tons)[0]


def _normalize_sheet_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def _normalize_sheet_key(value: Any) -> str:
    if value is None:
        return ""
    return _normalized_sheet_key_text(str(value))


@lru_cache(maxsize=512)
def _normalized_sheet_key_text(value: str) -> str:
    # Headers/candidate names repeat for every row; their normalization is pure.
    return "".join(ch for ch in value.strip().lower() if ch.isalnum())


def _sheet_get(row: dict, *names: str) -> str:
    for name in names:
        key = _normalize_sheet_key(name)
        if key in row:
            return _as_str(row.get(key))
    return ""


def _fetch_google_sheet_rows() -> List[dict]:
    # Normalized-rows cache for this module, keyed by the SHARED
    # yard_google_sheets source_version instead of a time TTL. As long as
    # the primary sheet hasn't changed, this never re-normalizes the raw
    # CSV rows; it only rebuilds once per new source_version. The raw CSV
    # rows themselves still come from the shared yard_google_sheets cache,
    # so this never triggers an independent Google download.
    version = yard_google_sheets.get_source_version()

    with _sheet_cache_lock:
        if _SHEET_CACHE["rows"] and _SHEET_CACHE["source_version"] == version:
            return _SHEET_CACHE["rows"]
        cached_rows = _SHEET_CACHE["rows"]

    try:
        raw_rows = yard_google_sheets.fetch_sheet_rows()

        rows: List[dict] = []
        for raw_row in raw_rows:
            if not raw_row:
                continue

            normalized_row: dict = {}
            for col, value in raw_row.items():
                normalized_row[_normalize_sheet_key(col)] = _normalize_sheet_text(value)

            if any(str(v).strip() for v in normalized_row.values()):
                rows.append(normalized_row)

        with _sheet_cache_lock:
            _SHEET_CACHE["rows"] = rows
            _SHEET_CACHE["source_version"] = version
            _SHEET_CACHE["fetched_at"] = time.time()
            _SHEET_CACHE["error"] = None
        return rows

    except Exception as exc:
        with _sheet_cache_lock:
            _SHEET_CACHE["error"] = str(exc)
        if cached_rows:
            return cached_rows
        raise


def force_refresh_sheet_cache() -> None:
    """Explicit controlled refresh for operator "Recheck Live Yard" actions.

    Goes through the shared single-flight cache (so concurrent recheck
    clicks never trigger duplicate Google downloads) for ONE forced network
    fetch, then invalidates this module's own derived caches so the very
    next call rebuilds them from the freshly fetched rows. It does NOT
    invalidate the central yard_google_sheets cache and does NOT perform a
    second Google request — the already-fresh rows fetched above are
    reused by _fetch_google_sheet_rows() on the next call.
    """
    # Never block a Waitress request on Google. Ask the shared sync service to
    # refresh in the background and keep serving the current local snapshot.
    yard_google_sheets.request_background_sheet_refresh()
    with _sheet_cache_lock:
        _SHEET_CACHE["source_version"] = None
    with _dispatch_source_cache_lock:
        _DISPATCH_SOURCE_CACHE["source_version"] = None


def _sheet_item_type(row: dict) -> str:
    pk = _sheet_get(row, "PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH").upper()
    material_number = _sheet_get(row, "Material Number", "Material", "Material No").upper()
    pdtype = _sheet_get(row, "BATCH-V_PDTYPE", "Object", "Product Type").upper()

    if pk.startswith("PL"):
        return "Plate"
    if pk.startswith("CO"):
        return "Coil"
    if "COIL" in pdtype or material_number.startswith("CO") or material_number.startswith("CS"):
        return "Coil"
    return "Plate"


def _is_removed_mvt(mvt: Any) -> bool:
    return _as_str(mvt) in {"601", "641"}


def _row_to_dispatch_item(row: dict, index: int) -> Optional[dict]:
    mvt = _sheet_get(row, "MVT")
    if _is_removed_mvt(mvt):
        return None

    bin_code = _norm_bin(_sheet_get(row, "Batch Storage Bin", "BinNo", "Storage Bin", "Bin"))
    if not bin_code:
        return None

    pk_mat_batch = _sheet_get(row, "PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH")
    batch = _sheet_get(row, "Batch", "Batch No", "BATCH")
    material_number = _sheet_get(row, "Material Number", "Material", "Material No")
    product_type = _sheet_get(row, "BATCH-V_PDTYPE", "Object", "Product Type")

    # Visible ID must be Batch first. PK_Mat_batch is kept only as extra reference.
    plate_id = batch or pk_mat_batch or material_number or f"ROW-{index + 1}"

    so_no = _sheet_get(row, "SO No", "SO_NO", "Sales Order", "Sales Order No", "SalesOrder")
    so_item = _sheet_get(row, "SO_ITEM", "SO Item", "Sales Order Item", "SalesOrderItem")

    # Dispatch FG/WIP authority is the live Google Sheet ``Status`` column ONLY.
    status = _sheet_get(row, "Status", "STATUS").upper()
    payment_status = _sheet_get(row, "Payment Status", "Payment_Status", "PaymentStatus")

    sold_to_name = _sheet_get(row, "Sold to party Name", "Sold To Party Name", "CustomerName")
    ship_to_name = _sheet_get(row, "Ship to party Name", "Ship To Party Name")
    sold_to_city = _sheet_get(row, "Sold to party City", "Sold To Party City", "CustomerCity")
    ship_to_city = _sheet_get(row, "Ship to party City", "Ship To Party City")
    sold_to_party = _sheet_get(row, "Sold to party", "Sold To Party", "Sold-to party")
    ship_to_party = _sheet_get(row, "Ship to party", "Ship To Party", "Ship-to party")

    length = _sheet_get(row, "BATCH-V_LENGTH", "V_LENGTH")
    width = _sheet_get(row, "BATCH-V_WIDTH", "V_WIDTH")
    thickness = _sheet_get(row, "BATCH-V_THICKNESS", "V_THICKNESS")
    length_m = _dimension_meters(length)
    width_m = _dimension_meters(width)

    return {
        "plate_id": plate_id,
        "item_id": plate_id,
        "PK_Mat_batch": pk_mat_batch,
        "material_number": material_number,
        "SO_No": so_no,
        "so_no": so_no,
        "SO_ITEM": so_item,
        "so_item": so_item,
        "type": _sheet_item_type(row),
        "BATCH-V_PDTYPE": product_type,
        "product_type": product_type,
        "bin": bin_code,
        "seq": index,
        "weight": _as_float(_sheet_get(row, "Qty", "Quantity", "Weight")),
        "status": status,
        "FI_Rel_text": _sheet_get(row, "FI_Rel_text", "FI Rel Text", "FI_RelStatus"),
        "SBU_RelStatus": _sheet_get(row, "SBU_RelStatus", "SBU_Rel_text", "SBU Rel Text"),
        "Payment_Status": payment_status,
        "payment_status": payment_status,
        # Keep the existing customer/city grouping behaviour unchanged.
        "CustomerCity": sold_to_city or ship_to_city,
        "customer": sold_to_name or ship_to_name,
        "sold_to_party_name": sold_to_name,
        "ship_to_party_name": ship_to_name,
        "ship_to_party_city": ship_to_city,
        "sold_to_party": sold_to_party,
        "ship_to_party": ship_to_party,
        "length": length,
        "width": width,
        "thickness": thickness,
        "length_m": round(length_m, 6) if length_m is not None else None,
        "width_m": round(width_m, 6) if width_m is not None else None,
        "dimension_class": _batch_dimension_class(length, width),
        "dimension_data_complete": bool(length_m is not None and width_m is not None),
        "pieces": _sheet_get(row, "BATCH-V_PIECES", "V_PIECES"),
        "grade": _sheet_get(row, "BATCH-V_INT_GRADE", "V_INT_GRADE", "BATCH-P_EXT_GRADE", "V_EXT_GRADE"),
        "SLocation": _sheet_get(row, "SLocation", "S Location", "Storage Location"),
        "MVT": mvt,
    }

def _build_active_bin_entries_from_google_sheet() -> Dict[str, List[dict]]:
    rows = _fetch_google_sheet_rows()
    assigned_bins: Dict[str, List[dict]] = defaultdict(list)
    seq_by_bin: Dict[str, int] = defaultdict(int)

    for index, row in enumerate(rows):
        item = _row_to_dispatch_item(row, index)
        if not item:
            continue

        bin_code = _norm_bin(item.get("bin"))
        if not bin_code:
            continue

        item["seq"] = seq_by_bin[bin_code]
        seq_by_bin[bin_code] += 1
        assigned_bins[bin_code].append(item)

    # Stack height is based on every current material row in the physical bin,
    # before FI/FG/payment eligibility is applied.  This keeps From Top/Bottom
    # operationally correct even when an in-between batch is not dispatchable.
    for items in assigned_bins.values():
        _annotate_stack_positions(items)

    return dict(assigned_bins)


def get_active_bin_entries_from_google_sheet() -> Dict[str, List[dict]]:
    """Return the canonical, source_version-cached bin/item structure built
    from the shared Google Sheet cache. For one source_version, the
    normalize -> item-build -> group-by-bin -> stack-annotate pipeline runs
    ONCE; every subsequent call (ordinary Dispatch page loads, plan
    rebuilds, live warning checks, suggestions API, ...) reuses the result
    until the source_version changes.

    The returned dict/lists/item-dicts are SHARED and must be treated as
    READ-ONLY. Use _get_dispatch_assigned_bins() if the caller needs to
    mutate individual items.
    """
    version = yard_google_sheets.get_source_version()

    with _dispatch_source_cache_lock:
        if (
            _DISPATCH_SOURCE_CACHE["assigned_bins"] is not None
            and _DISPATCH_SOURCE_CACHE["source_version"] == version
        ):
            return _DISPATCH_SOURCE_CACHE["assigned_bins"]

    with _dispatch_source_build_lock:
        # Double-check after winning the build lock; another request may have
        # completed this source_version while we were waiting.
        with _dispatch_source_cache_lock:
            if (
                _DISPATCH_SOURCE_CACHE["assigned_bins"] is not None
                and _DISPATCH_SOURCE_CACHE["source_version"] == version
            ):
                return _DISPATCH_SOURCE_CACHE["assigned_bins"]
        built = _build_active_bin_entries_from_google_sheet()
        with _dispatch_source_cache_lock:
            _DISPATCH_SOURCE_CACHE["assigned_bins"] = built
            _DISPATCH_SOURCE_CACHE["source_version"] = version
        return built


def _get_dispatch_assigned_bins(get_active_bin_entries: Callable[[], Dict[str, List[dict]]]) -> Dict[str, List[dict]]:
    try:
        canonical = get_active_bin_entries_from_google_sheet()
        if canonical:
            # Dispatch planning code (reconciliation, plan authorization,
            # target-bin assignment, ...) adds/overwrites fields on
            # individual items. Never let that mutate the shared
            # source_version-cached structure above: hand back a fresh
            # shallow copy of every item dict (cheap) while still reusing
            # the already-built/annotated bin lists (the expensive part).
            return {
                bin_code: [dict(item) for item in items]
                for bin_code, items in canonical.items()
            }
    except Exception as exc:
        print(f"⚠️ Dispatch suggestions GoogleSheet fetch failed: {exc}. Falling back to active bin entries.")

    return get_active_bin_entries()


def _norm_city(city: Any) -> str:
    s = _as_str(city).lower()
    s = " ".join(s.split())
    return s


def _norm_customer(cust: Any) -> str:
    s = _as_str(cust).lower()
    s = " ".join(s.split())
    return s


def _norm_so_no(so_no: Any) -> str:
    s = _as_str(so_no).upper()
    s = " ".join(s.split())
    return s


def _norm_so_item(so_item: Any) -> str:
    """Normalize SAP SO item values such as 000020, 20.0 and SO|000020 to 20."""
    raw = _as_str(so_item).upper()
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


def _so_group_key(item: dict) -> str:
    so_no = _norm_so_no(item.get("SO_No") or item.get("so_no"))
    if so_no:
        return so_no
    # If SO No is missing, do not silently mix unknown SO material together.
    fallback_id = _as_str(item.get("plate_id") or item.get("item_id"))
    return f"NO_SO:{fallback_id}"


def _display_so_nos(items: List[dict]) -> str:
    """Return all distinct Sales Order numbers represented in the lot.

    Multiple SO Nos may be present after the user-controlled delivery-destination
    validation. The display remains stable so
    the DO key, table, WhatsApp text and attachment all show the same SO set.
    """
    seen = set()
    vals: List[str] = []
    for it in items or []:
        raw = _as_str(it.get("SO_No") or it.get("so_no"))
        norm = _norm_so_no(raw)
        if not raw or not norm or norm in seen:
            continue
        seen.add(norm)
        vals.append(raw)

    def sort_key(v: str):
        n = _norm_so_no(v)
        return (0, int(n)) if n.isdigit() else (1, n)

    vals.sort(key=sort_key)
    return ", ".join(vals)


def _display_so_no(items: List[dict]) -> str:
    """Backward-compatible alias; now returns every SO represented in the lot."""
    return _display_so_nos(items)


def _display_so_items(items: List[dict]) -> str:
    """Return distinct ``SO No / SO Item`` pairs represented in the lot.

    SO_ITEM remains traceability information rather than a truck-lot boundary.
    Because a truck may now contain multiple SO Nos (and even multiple customers) for
    the exact same Ship to party City, the SO No is included with each item to avoid ambiguity.
    """
    seen = set()
    vals: List[Tuple[str, str]] = []
    for it in items or []:
        so_no = _as_str(it.get("SO_No") or it.get("so_no"))
        so_norm = _norm_so_no(so_no)
        so_item = _norm_so_item(it.get("SO_ITEM") or it.get("so_item"))
        key = (so_norm, so_item)
        if not so_norm or not so_item or key in seen:
            continue
        seen.add(key)
        vals.append((so_no, so_item))

    def sort_key(pair: Tuple[str, str]):
        so_no, so_item = pair
        so_norm = _norm_so_no(so_no)
        so_key = (0, int(so_norm)) if so_norm.isdigit() else (1, so_norm)
        item_key = (0, int(so_item)) if so_item.isdigit() else (1, so_item)
        return so_key + item_key

    vals.sort(key=sort_key)
    return ", ".join(f"{so_no}/{so_item}" for so_no, so_item in vals)

def _unique_join(items: List[dict], key: str, separator: str = " / ") -> str:
    seen = set()
    values: List[str] = []
    for item in items or []:
        value = _as_str(item.get(key))
        if not value:
            continue
        norm = " ".join(value.lower().split())
        if norm in seen:
            continue
        seen.add(norm)
        values.append(value)
    return separator.join(values)


def _so_item_weight_breakdown(items: List[dict]) -> List[dict]:
    """Weight traceability by SO No + SO Item.

    Item numbers such as 10/20 repeat across different sales orders, therefore a
    multi-SO truck must never aggregate them only by SO_ITEM.
    """
    weights: Dict[Tuple[str, str], float] = defaultdict(float)
    display_so: Dict[Tuple[str, str], str] = {}
    for item in items or []:
        so_raw = _as_str(item.get("SO_No") or item.get("so_no")) or "—"
        so_norm = _norm_so_no(so_raw) or so_raw
        so_item = _norm_so_item(item.get("SO_ITEM") or item.get("so_item")) or "—"
        key = (so_norm, so_item)
        display_so.setdefault(key, so_raw)
        weights[key] += max(0.0, _as_float(item.get("weight")))

    def sort_key(pair):
        (so_no, so_item), _weight = pair
        so_key = (0, int(so_no)) if str(so_no).isdigit() else (1, str(so_no))
        item_key = (0, int(so_item)) if str(so_item).isdigit() else (1, str(so_item))
        return so_key + item_key

    return [
        {"so_no": display_so[(so_no, so_item)], "so_item": so_item, "weight": round(weight, 3)}
        for (so_no, so_item), weight in sorted(weights.items(), key=sort_key)
    ]

def _lot_business_details(items: List[dict]) -> Dict[str, Any]:
    so_item_weights = _so_item_weight_breakdown(items)
    odc_batches = [
        item for item in items or []
        if _batch_dimension_class(item.get("length"), item.get("width")) == "ODC"
    ]
    dimension_complete = all(
        _dimension_meters(item.get("length")) is not None
        and _dimension_meters(item.get("width")) is not None
        for item in items or []
    )
    return {
        "sold_to_party_name": _unique_join(items, "sold_to_party_name"),
        "ship_to_party_name": _unique_join(items, "ship_to_party_name"),
        "ship_to_party_city": _unique_join(items, "ship_to_party_city", ", "),
        "sold_to_party": _unique_join(items, "sold_to_party"),
        "ship_to_party": _unique_join(items, "ship_to_party"),
        "payment_status": _unique_join(items, "Payment_Status", ", ") or _unique_join(items, "payment_status", ", "),
        "so_item_weights": so_item_weights,
        "so_item_weights_text": ", ".join(
            f"{row.get('so_no', '—')} / {row['so_item']}: {row['weight']:.3f} T" for row in so_item_weights
        ),
        "vehicle_type": "ODC" if odc_batches else "Normal",
        "odc_batch_count": len(odc_batches),
        "dimension_data_complete": dimension_complete,
    }

def _norm_bin(b: Any) -> str:
    return _as_str(b).upper().replace(" ", "")


def _bay_of_bin(bin_code: str) -> str:
    """
    Returns bay identifier derived from bin prefix.
    Supports: EF, DE, CD, AC, CTLDE, CTLCD.
    """
    b = _norm_bin(bin_code)

    # CTL first (more specific prefixes)
    if b.startswith("CTLDE"):
        return "CTLDE"
    if b.startswith("CTLCD"):
        return "CTLCD"

    # Main bays
    if b.startswith("EF"):
        return "EF"
    if b.startswith("DE"):
        return "DE"
    if b.startswith("CD"):
        return "CD"
    if b.startswith("AC"):
        return "AC"

    return ""


def _is_coil(item: dict) -> bool:
    return "coil" in _as_str(item.get("type")).lower()


def _type_group(item: dict) -> str:
    # keep it simple: either COIL or PLATE (everything else treated as plate)
    return "COIL" if _is_coil(item) else "PLATE"


def _bin_meta_map(zones: List[dict]) -> Dict[str, dict]:
    m = {}
    for z in zones or []:
        b = _norm_bin(z.get("bin"))
        if b:
            m[b] = dict(z)
    return m


def _stack_order_key(item: dict) -> Tuple[int, str, str]:
    """
    We rely on seq created by get_active_bin_entries():
      - seq 0 = bottom (oldest in that bin)
      - seq last = top
    For top-first: sort by seq descending.
    """
    seq = item.get("seq", 0)
    try:
        seq = int(seq)
    except Exception:
        seq = 0
    pid = _as_str(item.get("plate_id") or item.get("item_id"))
    b = _norm_bin(item.get("bin"))
    return (-seq, b, pid)


def _annotate_stack_positions(items: List[dict]) -> None:
    if not items:
        return

    def seq_value(item: dict, fallback: int) -> Tuple[int, int]:
        try:
            return int(item.get("seq", fallback)), fallback
        except Exception:
            return fallback, fallback

    ordered_indexes = sorted(range(len(items)), key=lambda idx: seq_value(items[idx], idx))
    total = len(ordered_indexes)
    for rank_from_bottom, idx in enumerate(ordered_indexes, 1):
        items[idx]["from_bottom"] = rank_from_bottom
        items[idx]["from_top"] = total - rank_from_bottom + 1
        items[idx]["stack_total"] = total


def _flatten_items(assigned_bins: Dict[str, List[dict]]) -> List[dict]:
    out: List[dict] = []
    for b, items in (assigned_bins or {}).items():
        if not items:
            continue
        copied: List[dict] = []
        for it in items:
            d = dict(it or {})
            d["bin"] = _norm_bin(d.get("bin") or b)
            copied.append(d)
        _annotate_stack_positions(copied)
        out.extend(copied)
    # Top preference across the whole yard. Planning may combine bays now, but
    # stack order still remains useful for selecting easier-to-handle batches.
    out.sort(key=_stack_order_key)
    return out


def _is_plan_authorised_item(item: dict) -> bool:
    """Return True only when this physical batch came through a dated uploaded plan.

    The marker keeps dated-plan grouping/traceability separate from legacy/global yard
    planning. It no longer overrides the live Google Sheet FG status requirement.
    """
    return bool(
        item.get("plan_authorized")
        or item.get("quick_so_authorized")
        or item.get("plan_row_id")
        or item.get("plan_source_row")
        or item.get("plan_row_ids")
        or item.get("plan_source_rows")
    )


def _is_fg_status(item: dict) -> bool:
    """Dispatch FG authority: the live Google Sheet ``Status`` column ONLY."""
    return _as_str(item.get("status")).strip().upper() == "FG"


def _eligible(item: dict) -> bool:
    # FI Status and Payment Status are intentionally NOT eligibility gates.
    # They remain available in the item payload only for traceability/display.

    # Must be live FG under the Status-column rule above. Dated-plan authorization
    # never bypasses the live ``Status = FG`` requirement.
    if not _is_fg_status(item):
        return False

    # Every material authorised by a dated uploaded plan is eligible regardless of
    # its live Plate/Coil classifier. Preserve the Coil exclusion only for legacy
    # global-yard callers that did not come through an uploaded plan.
    if _is_coil(item) and not _is_plan_authorised_item(item):
        return False

    # Must have customer & city
    cust = _as_str(item.get("customer"))
    city = _as_str(item.get("CustomerCity"))
    if not cust or not city:
        return False

    # Not dispatched
    st = _as_str(item.get("status")).lower()
    if st == "dispatched":
        return False

    # A physical storage bin is still required, but the bay itself is no longer an
    # eligibility boundary. This intentionally allows plan-authorised material from
    # different / non-standard yard bays to participate in the same truck plan.
    # Payment and FI remain informational; ``Status = FG`` is the live eligibility gate.
    if not _norm_bin(item.get("bin")):
        return False

    return True



def _is_quick_so_eligible(item: dict) -> bool:
    """Single authoritative Quick Dispatch eligibility rule (without reservations)."""
    return bool(_quick_material_classification(item).get("eligible"))


def _selection_identity_key(item: dict) -> Tuple[str, str]:
    """Return the destination identity used by the manual truck builders.

    Operations has defined ``Ship to party City`` as the authoritative destination for
    multi-customer / multi-SO truck clubbing. Customer, Sold-to, Ship-to party/code/name,
    SO No and SO_ITEM may therefore differ. Only the normalized live ``ship_to_party_city``
    value is used here. ``CustomerCity`` is deliberately NOT used as a fallback because it
    can represent Sold-to city and must never override the confirmed Ship-to-city rule.
    """
    city = _norm_city(item.get("ship_to_party_city"))
    return ("SHIP_TO_CITY", city) if city else ("MISSING_SHIP_TO_CITY", "")


def _selection_customer_key(item: dict) -> str:
    """Stable customer identity used by the multi-customer manual Dispatch UI."""
    return _norm_customer(
        item.get("sold_to_party")
        or item.get("sold_to_party_name")
        or item.get("customer")
    )


def _normalise_selected_customer_keys(value: Any) -> set[str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        values = []
    return {_norm_customer(x) for x in values if _norm_customer(x)}


def _validate_selected_customer(
    items: List[dict],
    selected_so_numbers: List[str],
    selected_customer_key: Any = "",
) -> None:
    """Ensure selected SOs belong to one of the operator-selected customers.

    ``selected_customer_key`` keeps its historical parameter name for API compatibility,
    but it may now be a string OR a list/set of customer keys.
    """
    requested = _normalise_selected_customer_keys(selected_customer_key)
    if not requested:
        return
    selected = {_norm_so_no(x) for x in (selected_so_numbers or []) if _norm_so_no(x)}
    represented = {
        _selection_customer_key(item)
        for item in (items or [])
        if (not selected or _norm_so_no(item.get("SO_No") or item.get("so_no")) in selected)
        and _selection_customer_key(item)
    }
    outside = sorted(x for x in represented if x not in requested)
    if outside:
        raise ValueError(
            "One or more selected SO Nos do not belong to the selected customer list. "
            "Re-select the customer(s) and SO Nos."
        )


def _validate_selected_so_compatibility(items: List[dict], selected_so_numbers: List[str]) -> Dict[str, Any]:
    """Enforce ONE normalized ``Ship to party City`` for one manual truck.

    Customer, Sold-to, Ship-to party/code/name, SO No and SO_ITEM may differ. The ONLY
    destination-clubbing boundary is the live Google Sheet ``Ship to party City`` value.
    This backend validation keeps the rule authoritative even if a browser request bypasses
    the SO dropdown filtering.
    """
    selected_order = []
    seen_selected = set()
    for value in selected_so_numbers or []:
        key = _norm_so_no(value)
        if key and key not in seen_selected:
            seen_selected.add(key)
            selected_order.append(key)

    by_so: Dict[str, List[dict]] = defaultdict(list)
    for item in items or []:
        so_no = _norm_so_no(item.get("SO_No") or item.get("so_no"))
        if so_no and (not seen_selected or so_no in seen_selected):
            by_so[so_no].append(item)

    identity_by_so: Dict[str, Tuple[str, str]] = {}
    for so_no in selected_order:
        rows = by_so.get(so_no) or []
        if not rows:
            continue
        identities = {_selection_identity_key(row) for row in rows}
        cities = {identity[1] for identity in identities if identity[0] == "SHIP_TO_CITY" and identity[1]}
        missing_city = any(identity[0] == "MISSING_SHIP_TO_CITY" for identity in identities)
        if missing_city:
            raise ValueError(
                f"SO {so_no} has a blank Ship to party City in the live yard. "
                "It cannot be clubbed until Ship to party City is available."
            )
        if len(cities) != 1:
            raise ValueError(
                f"SO {so_no} has inconsistent Ship to party City values in the live yard. "
                "It cannot be combined into one truck until the city data is consistent."
            )
        identity_by_so[so_no] = ("SHIP_TO_CITY", next(iter(cities)))

    comparable = [so for so in selected_order if so in identity_by_so]
    if len(comparable) > 1:
        base_so = comparable[0]
        base_identity = identity_by_so[base_so]
        incompatible = [so for so in comparable[1:] if identity_by_so[so] != base_identity]
        if incompatible:
            raise ValueError(
                "Selected SO Nos cannot be combined in one truck because their Ship to party City "
                "values are different. Customer, Sold-to and Ship-to party/code may differ, but "
                f"Ship to party City must be the same. SO {base_so} is not compatible with SO {', '.join(incompatible)}."
            )

    if comparable:
        selected_rows = [row for so in comparable for row in (by_so.get(so) or [])]
        example = selected_rows[0]
        return {
            "customer": _all_customer_names_label(selected_rows),
            "sold_to_party_name": _unique_join(selected_rows, "sold_to_party_name"),
            "sold_to_party": _unique_join(selected_rows, "sold_to_party"),
            "ship_to_party_name": _as_str(example.get("ship_to_party_name")),
            "ship_to_party": _as_str(example.get("ship_to_party")),
            "ship_to_party_city": _as_str(example.get("ship_to_party_city") or example.get("CustomerCity")),
        }
    return {}


def build_quick_so_catalog(
    assigned_bins: Dict[str, List[dict]],
    *,
    reserved_batch_ids: Optional[set[str]] = None,
) -> List[dict]:
    """Return every live SO with one reconciled eligibility/exclusion breakdown.

    ``reserved_batch_ids`` keeps the historical argument name for API compatibility,
    but callers should now pass composite Quick material identities.  Raw Google rows
    provide the audit totals; the physical optimizer universe is classified with the
    exact same rule, so displayed Available weight and optimizer weight cannot drift.
    """
    reserved = {str(x).strip().upper() for x in (reserved_batch_ids or set()) if str(x).strip()}

    raw_by_so: Dict[str, dict] = {}
    for index, row in enumerate(_fetch_google_sheet_rows()):
        probe = _row_to_quick_probe(row, index)
        so_key = _norm_so_no(probe.get("SO_No"))
        if not so_key:
            continue
        rec = raw_by_so.setdefault(so_key, {
            "so_no": _as_str(probe.get("SO_No")) or so_key,
            "live_rows": 0, "live_weight_t": 0.0, "fg_rows": 0, "fg_weight_t": 0.0,
            "so_items": set(), "customers": [], "ship_to_names": [], "sold_to_names": [],
            "sold_to_parties": [], "ship_to_parties": [], "ship_to_cities": [],
            "product_types": set(), "excluded": defaultdict(lambda: {"rows": 0, "weight_t": 0.0, "reason": ""}),
        })
        w = max(0.0, _as_float(probe.get("weight")))
        rec["live_rows"] += 1; rec["live_weight_t"] += w
        if _is_fg_status(probe): rec["fg_rows"] += 1; rec["fg_weight_t"] += w
        item_no = _norm_so_item(probe.get("SO_ITEM"))
        if item_no: rec["so_items"].add(item_no)
        for bucket, value in (
            ("customers", probe.get("sold_to_party_name") or probe.get("customer")),
            ("ship_to_names", probe.get("ship_to_party_name")),
            ("sold_to_names", probe.get("sold_to_party_name")),
            ("sold_to_parties", probe.get("sold_to_party")),
            ("ship_to_parties", probe.get("ship_to_party")),
            ("ship_to_cities", probe.get("ship_to_party_city")),
        ):
            value = _as_str(value)
            if value and value not in rec[bucket]: rec[bucket].append(value)
        pdtype = _norm_pdtype(probe.get("BATCH-V_PDTYPE") or probe.get("product_type"))
        if pdtype: rec["product_types"].add(pdtype)
        cls = _quick_material_classification(probe, reserved_material_ids=reserved)
        if not cls.get("eligible"):
            ex = rec["excluded"][str(cls.get("code") or "OTHER")]
            ex["rows"] += 1; ex["weight_t"] += w; ex["reason"] = str(cls.get("reason") or "Excluded")

    eligible_by_so: Dict[str, List[dict]] = defaultdict(list)
    excluded_physical_by_so: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(lambda: defaultdict(lambda: {"rows": 0, "weight_t": 0.0, "reason": ""}))
    for item in _flatten_items(assigned_bins or {}):
        so_key = _norm_so_no(item.get("SO_No") or item.get("so_no"))
        if not so_key:
            continue
        cls = _quick_material_classification(item, reserved_material_ids=reserved)
        if cls.get("eligible"):
            eligible_by_so[so_key].append(item)
        else:
            ex = excluded_physical_by_so[so_key][str(cls.get("code") or "OTHER")]
            ex["rows"] += 1; ex["weight_t"] += max(0.0, _as_float(item.get("weight"))); ex["reason"] = str(cls.get("reason") or "Excluded")

    all_keys = set(raw_by_so) | set(eligible_by_so)
    out: List[dict] = []
    for so_key in all_keys:
        raw = raw_by_so.get(so_key) or {
            "so_no": so_key, "live_rows": 0, "live_weight_t": 0.0, "fg_rows": 0, "fg_weight_t": 0.0,
            "so_items": set(), "customers": [], "ship_to_names": [], "sold_to_names": [],
            "sold_to_parties": [], "ship_to_parties": [], "ship_to_cities": [],
            "product_types": set(), "excluded": {},
        }
        items = list(eligible_by_so.get(so_key) or []); items.sort(key=_stack_order_key)
        item_numbers = sorted(set(raw.get("so_items") or set()) | {
            _norm_so_item(x.get("SO_ITEM") or x.get("so_item")) for x in items if _norm_so_item(x.get("SO_ITEM") or x.get("so_item"))
        }, key=lambda v: (0, int(v)) if str(v).isdigit() else (1, str(v)))
        by_bin: Dict[str, float] = defaultdict(float)
        for x in items:
            b = _norm_bin(x.get("bin"))
            if b: by_bin[b] += max(0.0, _as_float(x.get("weight")))
        eligible_weight = round(_sum_weights(items), 3)
        eligible = bool(items and eligible_weight > 0.0)
        ship_cities = [x for x in (raw.get("ship_to_cities") or []) if _as_str(x)]
        ship_to_city = _unique_join(items, "ship_to_party_city", ", ") if items else " / ".join(ship_cities)
        sold_to_name = _unique_join(items, "sold_to_party_name") if items else " / ".join(raw.get("sold_to_names") or [])
        ship_to_name = _unique_join(items, "ship_to_party_name") if items else " / ".join(raw.get("ship_to_names") or [])
        sold_to_party = _unique_join(items, "sold_to_party") if items else " / ".join(raw.get("sold_to_parties") or [])
        ship_to_party = _unique_join(items, "ship_to_party") if items else " / ".join(raw.get("ship_to_parties") or [])
        customer = sold_to_name or ((raw.get("customers") or [""])[0])
        city = ship_to_city
        customer_key = _norm_customer(sold_to_party or sold_to_name or customer)

        exclusions = []
        raw_ex = raw.get("excluded") or {}
        # Raw audit is the authoritative exclusion breakdown.  Physical overlay is used
        # only as a fallback for an edge row absent from the raw directory snapshot.
        source_ex = raw_ex if raw_ex else excluded_physical_by_so.get(so_key, {})
        for code, info in source_ex.items():
            wt = round(_as_float(info.get("weight_t")), 3)
            rows = int(info.get("rows") or 0)
            if rows or wt > 0:
                exclusions.append({"code": code, "reason": _as_str(info.get("reason")) or code, "rows": rows, "weight_t": wt})
        exclusions.sort(key=lambda x: (-x["weight_t"], -x["rows"], x["code"]))
        reserved_weight = round(sum(x["weight_t"] for x in exclusions if x["code"] == "RESERVED"), 3)
        reserved_rows = sum(x["rows"] for x in exclusions if x["code"] == "RESERVED")
        if eligible:
            reason = ""
        elif exclusions:
            reason = exclusions[0]["reason"]
        elif _as_float(raw.get("fg_weight_t")) <= 0:
            reason = "No live FG material"
        else:
            reason = "No available live FG Plate/CTL Plate material"

        out.append({
            "so_no": _as_str(raw.get("so_no")) or so_key,
            "customer_key": customer_key, "customer_label": sold_to_name or customer or sold_to_party,
            "customer": customer, "city": city, "ship_to_party_name": ship_to_name,
            "sold_to_party_name": sold_to_name, "sold_to_party": sold_to_party,
            "ship_to_party": ship_to_party, "ship_to_party_city": ship_to_city,
            "so_items": item_numbers, "so_items_text": ", ".join(item_numbers),
            "live_rows": int(raw.get("live_rows") or 0), "live_weight_t": round(_as_float(raw.get("live_weight_t")), 3),
            "fg_rows": int(raw.get("fg_rows") or 0), "fg_weight_t": round(_as_float(raw.get("fg_weight_t")), 3),
            "eligible_weight_t": eligible_weight, "eligible_weight": eligible_weight,
            "eligible_batches": len(items), "batch_count": len(items), "eligible": eligible, "reason": reason,
            "reserved_batches": int(reserved_rows), "reserved_weight_t": reserved_weight,
            "excluded_weight_t": round(max(0.0, _as_float(raw.get("fg_weight_t")) - eligible_weight), 3),
            "exclusion_breakdown": exclusions, "bin_count": len(by_bin),
            "largest_single_bin_weight": round(max(by_bin.values()) if by_bin else 0.0, 3),
            "bins": sorted(by_bin),
            "product_types": sorted(set(raw.get("product_types") or set()) | {
                _norm_pdtype(x.get("BATCH-V_PDTYPE") or x.get("product_type")) for x in items if _norm_pdtype(x.get("BATCH-V_PDTYPE") or x.get("product_type"))
            }),
        })

    out.sort(key=lambda x: (0, int(_norm_so_no(x.get("so_no")))) if _norm_so_no(x.get("so_no")).isdigit() else (1, _norm_so_no(x.get("so_no"))))
    return out


def normalize_requested_truck_capacity(value: Any) -> float:
    """Validate the operator-entered required truck weight for manual builders.

    The historical function name is kept so existing callers do not break.  Unlike the
    legacy automatic planner, the user-controlled workflow accepts any sensible positive
    truck target and applies the fixed +/- 1.00 T whole-batch tolerance.
    """
    try:
        raw = _as_str(value).replace(",", "")
        capacity = float(raw) if raw else 0.0
    except Exception as exc:
        raise ValueError("Enter a valid required Truck Weight in tons, for example 32 or 40.") from exc
    if not math.isfinite(capacity) or capacity <= USER_SELECTED_TOLERANCE_TONS:
        raise ValueError("Required Truck Weight must be greater than 1.00 T.")
    return round(capacity, 3)


def requested_truck_band(value: Any) -> Tuple[float, float]:
    capacity = normalize_requested_truck_capacity(value)
    return (
        round(max(0.0, capacity - USER_SELECTED_TOLERANCE_TONS), 3),
        round(capacity + USER_SELECTED_TOLERANCE_TONS, 3),
    )


def _requested_subset_for_capacity(items: List[dict], requested_capacity: Any) -> Tuple[List[dict], float]:
    """Find one whole-batch subset inside the operator-selected 32/40 T band.

    The subset-sum DP works in 0.01 T units.  It first minimizes deviation from the
    nominal 32/40 T value and then prefers the heavier equal-deviation result.  Item
    ordering therefore remains available as an operational tie-breaker.
    """
    nominal = normalize_requested_truck_capacity(requested_capacity)
    band_min, band_max = requested_truck_band(nominal)
    ordered = [x for x in items if 0.0 < _as_float(x.get("weight")) <= band_max + 1e-9]
    if not ordered:
        return [], 0.0

    # SAP/yard weights are normally stored to three decimals, so use 0.001 T units.
    # This avoids rejecting a valid 39-41 T combination merely because each batch was
    # rounded upward to 0.01 T during subset search.
    max_units = int(math.floor(band_max * 1000.0 + 1e-9))
    min_units = int(math.ceil(band_min * 1000.0 - 1e-9))
    target_units = int(round(nominal * 1000.0))
    weights = [max(1, int(round(max(0.0, _as_float(x.get("weight"))) * 1000.0))) for x in ordered]
    mask_limit = (1 << (max_units + 1)) - 1
    prefixes: List[int] = [1]
    bits = 1
    for units in weights:
        bits |= (bits << units) & mask_limit
        prefixes.append(bits)

    reachable = [u for u in range(min_units, max_units + 1) if (bits >> u) & 1]
    if not reachable:
        return [], 0.0
    reachable.sort(key=lambda u: (abs(u - target_units), -u))

    for desired in reachable[:96]:
        remaining_units = desired
        chosen_indexes: List[int] = []
        for i in range(len(ordered) - 1, -1, -1):
            units = weights[i]
            if remaining_units >= units and ((prefixes[i] >> (remaining_units - units)) & 1):
                chosen_indexes.append(i)
                remaining_units -= units
            if remaining_units == 0:
                break
        if remaining_units != 0 or not chosen_indexes:
            continue
        chosen_indexes.reverse()
        chosen = [ordered[i] for i in chosen_indexes]
        actual = _sum_weights(chosen)
        if band_min - 1e-9 <= actual <= band_max + 1e-9:
            return chosen, round(actual, 6)
    return [], 0.0


def _requested_load_score(chosen: List[dict], weight: float, requested_capacity: float) -> Tuple[Any, ...]:
    """Operational ranking after the requested truck-band constraint is satisfied."""
    bins = {_norm_bin(x.get("bin")) for x in chosen if _norm_bin(x.get("bin"))}
    target_bin = _choose_target_bin_for_lot(chosen)
    move_items = [x for x in chosen if _norm_bin(x.get("bin")) != target_bin]
    move_weight = _sum_weights(move_items)
    # Highest tuple wins: One-Bin -> fewer bins -> fewer moved batches -> less moved
    # tonnage -> closer to nominal 32/40 -> top-stack preference -> stable heavier tie.
    top_score = sum(max(0, int(x.get("from_top") or 0)) for x in chosen)
    return (
        1 if len(bins) == 1 else 0,
        -len(bins),
        -len(move_items),
        -round(move_weight, 6),
        -round(abs(weight - requested_capacity), 6),
        -top_score,
        round(weight, 6),
    )


def _best_requested_truck_candidate(items: List[dict], requested_capacity: Any) -> Tuple[List[dict], float]:
    """Return the operations-best valid load for one user-requested truck."""
    nominal = normalize_requested_truck_capacity(requested_capacity)
    band_min, _band_max = requested_truck_band(nominal)
    if _sum_weights(items) < band_min - 1e-9:
        return [], 0.0

    candidates: List[Tuple[List[dict], float]] = []
    seen: set[Tuple[str, ...]] = set()

    def add(chosen: List[dict], weight: float) -> None:
        if not chosen:
            return
        low, high = requested_truck_band(nominal)
        if not (low - 1e-9 <= weight <= high + 1e-9):
            return
        sig = _selected_signature(chosen)
        if sig in seen:
            return
        seen.add(sig)
        candidates.append((chosen, round(weight, 6)))

    # Explicit one-bin search is essential because One-Bin Ready is the first
    # operational preference once the chosen truck band is satisfied.
    by_bin: Dict[str, List[dict]] = defaultdict(list)
    for item in items:
        b = _norm_bin(item.get("bin"))
        if b:
            by_bin[b].append(item)
    for _bin_code, bin_items in sorted(by_bin.items(), key=lambda kv: (-_sum_weights(kv[1]), -len(kv[1]), kv[0])):
        if _sum_weights(bin_items) < band_min - 1e-9:
            continue
        for ordered in (
            sorted(bin_items, key=_stack_order_key),
            sorted(bin_items, key=lambda x: (-_as_float(x.get("weight")), _stack_order_key(x))),
        ):
            chosen, weight = _requested_subset_for_capacity(ordered, nominal)
            add(chosen, weight)

    # Whole selected-SO pool. Different selected SO Nos are intentionally allowed to
    # contribute to the same truck; only Normal/ODC segregation is applied by the caller.
    bin_totals: Dict[str, float] = defaultdict(float)
    for item in items:
        bin_totals[_norm_bin(item.get("bin"))] += max(0.0, _as_float(item.get("weight")))
    orderings = [
        sorted(items, key=_stack_order_key),
        sorted(items, key=lambda x: (-bin_totals.get(_norm_bin(x.get("bin")), 0.0), _norm_bin(x.get("bin")), _stack_order_key(x))),
        sorted(items, key=lambda x: (-_as_float(x.get("weight")), _stack_order_key(x))),
    ]
    for ordered in orderings:
        chosen, weight = _requested_subset_for_capacity(ordered, nominal)
        add(chosen, weight)

    if not candidates:
        return [], 0.0
    return max(candidates, key=lambda c: _requested_load_score(c[0], c[1], nominal))


def _best_odc_with_short_topup_candidate(
    odc_items: List[dict],
    short_items: List[dict],
    requested_capacity: Any,
) -> Tuple[List[dict], float]:
    """Build one ODC truck using shorter/Normal plates only as a top-up.

    This path is used only when Operations explicitly enables the ODC short-material
    option *and* ODC-only material cannot form a valid requested truck.  The final
    load must still stay inside the operator-entered +/- 1.00 T band and must contain
    both at least one ODC batch and at least one Normal/short batch.
    """
    nominal = normalize_requested_truck_capacity(requested_capacity)
    if not odc_items or not short_items:
        return [], 0.0

    odc = [dict(x) for x in odc_items if _as_float(x.get("weight")) > 0]
    short = [dict(x) for x in short_items if _as_float(x.get("weight")) > 0]
    if not odc or not short:
        return [], 0.0

    # Put ODC rows at the END of each ordering because the subset reconstruction walks
    # backwards.  That naturally keeps as much ODC material as possible and uses short
    # material only to complete the requested truck window.
    orderings = [
        sorted(short, key=_stack_order_key) + sorted(odc, key=_stack_order_key),
        sorted(short, key=lambda x: (-_as_float(x.get("weight")), _stack_order_key(x)))
        + sorted(odc, key=_stack_order_key),
        sorted(short, key=_stack_order_key)
        + sorted(odc, key=lambda x: (-_as_float(x.get("weight")), _stack_order_key(x))),
    ]

    candidates: List[Tuple[List[dict], float]] = []
    seen: set[Tuple[str, ...]] = set()
    for ordered in orderings:
        chosen, weight = _requested_subset_for_capacity(ordered, nominal)
        if not chosen:
            continue
        classes = {_dimension_group(x).upper() for x in chosen}
        if "ODC" not in classes or "NORMAL" not in classes:
            continue
        sig = _selected_signature(chosen)
        if sig in seen:
            continue
        seen.add(sig)
        candidates.append((chosen, weight))

    if not candidates:
        return [], 0.0

    def score(candidate: Tuple[List[dict], float]) -> Tuple[Any, ...]:
        chosen, weight = candidate
        odc_weight = _sum_weights([x for x in chosen if _dimension_group(x).upper() == "ODC"])
        short_weight = max(0.0, weight - odc_weight)
        return (
            round(odc_weight, 6),
            -round(abs(weight - nominal), 6),
            -round(short_weight, 6),
            *_requested_load_score(chosen, weight, nominal),
        )

    return max(candidates, key=score)


def _selected_so_available_payload(all_items: List[dict], selected_items: List[dict]) -> List[dict]:
    """Snapshot every eligible batch from the selected SO pool for the Created-DO PDF.

    The optimizer still uses only ``selected_items`` for the actual truck load. This reference
    list is presentation/audit data so the PDF can print ALL eligible batches available under
    the operator-selected SO Nos, with a YES/NO flag showing which batches are in the DO.
    """
    def ident(x: dict) -> Tuple[str, str, str, str, str]:
        return (
            _as_str(x.get("plate_id") or x.get("item_id")),
            _norm_so_no(x.get("SO_No") or x.get("so_no")),
            _norm_so_item(x.get("SO_ITEM") or x.get("so_item")),
            _norm_bin(x.get("bin")),
            f"{_as_float(x.get('weight')):.3f}",
        )

    remaining = defaultdict(int)
    for item in selected_items or []:
        remaining[ident(item)] += 1

    payload = _items_payload(list(all_items or []))
    for row in payload:
        key = ident(row)
        is_selected = remaining[key] > 0
        if is_selected:
            remaining[key] -= 1
        row["selected"] = is_selected
        row["selected_in_do"] = "YES" if is_selected else "NO"
    return payload


def build_user_selected_truck_from_items(
    eligible_items: List[dict],
    zones: List[dict],
    selected_so_numbers: List[str],
    requested_capacity: Any,
    selected_customer_key: Any = "",
    allow_short_with_odc: bool = False,
) -> dict:
    """Build exactly ONE user-controlled truck around the entered target, never an NTL.

    All eligible material belonging to SO Nos explicitly selected by the operator forms
    one candidate pool when those SOs belong to the operator-selected customer set and
    resolve to the same Ship to party City. Different customers are allowed.
    SO_ITEM is traceability only. Normal and ODC remain physically segregated by default;
    the explicit ``allow_short_with_odc`` option permits shorter/Normal top-up only when
    ODC-only material cannot complete the requested truck window.
    """
    nominal = normalize_requested_truck_capacity(requested_capacity)
    band_min, band_max = requested_truck_band(nominal)
    _ = _bin_meta_map(zones or [])

    clean_items = [dict(x) for x in eligible_items if _is_quick_so_eligible(x)]
    _validate_selected_customer(clean_items, selected_so_numbers, selected_customer_key)
    commercial_identity = _validate_selected_so_compatibility(clean_items, selected_so_numbers)
    by_dimension: Dict[str, List[dict]] = defaultdict(list)
    for item in clean_items:
        by_dimension[_dimension_group(item)].append(item)

    candidates: List[Tuple[List[dict], float]] = []
    odc_strict_candidate: Tuple[List[dict], float] = ([], 0.0)
    for _dimension, pool in by_dimension.items():
        candidate, weight = _best_requested_truck_candidate(pool, nominal)
        if candidate:
            candidates.append((candidate, weight))
            if str(_dimension).upper() == "ODC":
                odc_strict_candidate = (candidate, weight)

    # Operations-approved optional rule: when an ODC-only truck cannot reach the
    # requested band, allow shorter/Normal plates from the SAME selected customer/SO
    # destination pool to top it up.  If an ODC-only valid load already exists, keep
    # the historical strict ODC segregation and do not add short material.
    mixed_odc_candidate: Tuple[List[dict], float] = ([], 0.0)
    if bool(allow_short_with_odc) and not odc_strict_candidate[0]:
        mixed_odc_candidate = _best_odc_with_short_topup_candidate(
            by_dimension.get("ODC", []),
            by_dimension.get("Normal", []),
            nominal,
        )

    units: List[dict] = []
    chosen: List[dict] = []
    chosen_w = 0.0
    if mixed_odc_candidate[0]:
        chosen, chosen_w = mixed_odc_candidate
    elif candidates:
        chosen, chosen_w = max(candidates, key=lambda c: _requested_load_score(c[0], c[1], nominal))

    if chosen:
        chosen_classes = {_dimension_group(x).upper() for x in chosen}
        odc_short_topup_used = "ODC" in chosen_classes and "NORMAL" in chosen_classes
        odc_weight = round(_sum_weights([x for x in chosen if _dimension_group(x).upper() == "ODC"]), 3)
        short_topup_weight = round(max(0.0, chosen_w - odc_weight), 3) if odc_short_topup_used else 0.0
        _first_customer, city = _display_customer_city(chosen)
        cust = _all_customer_names_label(chosen)
        so_no = _display_so_nos(chosen)
        so_items = _display_so_items(chosen)
        bin_plan = _lot_bin_plan(chosen, lot_kind="USER_SELECTED")
        bay = _bay_of_bin(bin_plan.get("target_bin")) or _bay_of_bin(chosen[0].get("bin")) or "OTHER"
        units.append({
            "customer": cust,
            "city": city,
            "SO_No": so_no,
            "so_no": so_no,
            "SO_ITEM": so_items,
            "so_item": so_items,
            "SO_ITEMS": so_items,
            "bay": bay,
            "type_group": "PLATE",
            "dimension_class": "ODC" if odc_short_topup_used else _dimension_group(chosen[0]),
            "total_weight": round(chosen_w, 3),
            "target_tons": nominal,
            "truck_class_tons": nominal,
            "requested_truck_capacity_t": nominal,
            "allowed_min_tons": band_min,
            "allowed_max_tons": band_max,
            "utilization_pct": round((chosen_w / nominal) * 100.0, 1),
            "count": len(chosen),
            "items": _items_payload(chosen),
            "selected_so_available_items": _selected_so_available_payload(clean_items, chosen),
            "selected_so_available_batch_count": len(clean_items),
            "selected_so_available_weight": round(_sum_weights(clean_items), 3),
            "lot_kind": "USER_SELECTED",
            "selected_so_numbers": [_norm_so_no(x) for x in selected_so_numbers if _norm_so_no(x)],
            "odc_short_topup_enabled": bool(allow_short_with_odc),
            "odc_short_topup_used": bool(odc_short_topup_used),
            "odc_weight": odc_weight,
            "short_topup_weight": short_topup_weight,
            **_lot_business_details(chosen),
            **bin_plan,
        })

    selected_ids = {id(x) for x in chosen}
    remaining = [x for x in clean_items if id(x) not in selected_ids]
    ready_weight = round(_sum_weights(clean_items), 3)
    return {
        "units": units,
        "source_summary": {
            "ready_dispatch_weight": ready_weight,
            "ready_dispatch_batches": len(clean_items),
            "planned_full_weight": round(chosen_w, 3),
            "unplanned_ready_weight": round(_sum_weights(remaining), 3),
            "planned_ready_pct": round((chosen_w / ready_weight) * 100.0, 1) if ready_weight else 0.0,
            "full_truck_loads_total": 1 if units else 0,
            "requested_truck_capacity_t": nominal,
            "allowed_min_tons": band_min,
            "allowed_max_tons": band_max,
            "commercial_identity": commercial_identity,
            "odc_short_topup_enabled": bool(allow_short_with_odc),
            "odc_short_topup_used": bool(chosen and len({_dimension_group(x).upper() for x in chosen}) > 1 and any(_dimension_group(x).upper() == "ODC" for x in chosen)),
        },
        "remaining_items": _items_payload(remaining),
        "wip_opportunities": [],
    }


def _quick_weight_units(value: Any) -> int:
    """Conservative centi-ton representation used by the Quick SO subset DP."""
    w = max(0.0, _as_float(value))
    return max(1, int(math.ceil((w * 100.0) - 1e-9))) if w > 0 else 0


def _quick_subset_for_target(items: List[dict], target_tons: float) -> Tuple[List[dict], float]:
    """Find one whole-batch load close to ``target_tons`` inside the legacy broad search envelope; final validity still uses the approved truck bands.

    A bitset subset-sum DP keeps this fast even for large SO pools. 32 T and 40 T are
    *planning targets only* here; only the approved 31.00-33.00 T and 39.00-41.00 T bands are valid.
    """
    if not items:
        return [], 0.0

    ordered = [x for x in items if 0.0 < _as_float(x.get("weight")) <= MAX_LOAD_TONS + 1e-9]
    if not ordered:
        return [], 0.0

    max_units = int(math.floor(MAX_LOAD_TONS * 100.0 + 1e-9))
    min_units = int(math.ceil(MIN_LOAD_TONS * 100.0 - 1e-9))
    weights = [_quick_weight_units(x.get("weight")) for x in ordered]
    mask_limit = (1 << (max_units + 1)) - 1
    prefixes: List[int] = [1]
    bits = 1
    for units in weights:
        bits |= (bits << units) & mask_limit
        prefixes.append(bits)

    target_units = int(round(max(MIN_LOAD_TONS, min(MAX_LOAD_TONS, float(target_tons or 0.0))) * 100.0))
    reachable = [u for u in range(min_units, max_units + 1) if (bits >> u) & 1]
    if not reachable:
        return [], 0.0
    reachable.sort(key=lambda u: (abs(u - target_units), -u))

    # Rounding/ceil protection: if the first reconstructed centi-ton sum lands just
    # outside the true float window, try nearby reachable sums before giving up.
    for desired in reachable[:48]:
        remaining_units = desired
        chosen_indexes: List[int] = []
        for i in range(len(ordered) - 1, -1, -1):
            units = weights[i]
            if remaining_units >= units and ((prefixes[i] >> (remaining_units - units)) & 1):
                chosen_indexes.append(i)
                remaining_units -= units
            if remaining_units == 0:
                break
        if remaining_units != 0 or not chosen_indexes:
            continue
        chosen_indexes.reverse()
        chosen = [ordered[i] for i in chosen_indexes]
        actual = _sum_weights(chosen)
        if MIN_LOAD_TONS - 1e-9 <= actual <= MAX_LOAD_TONS + 1e-9:
            return chosen, round(actual, 6)
    return [], 0.0


def _quick_candidate_targets(total_weight: float) -> List[float]:
    """Diverse targets for global partitioning, including whole-pool average targets."""
    total = max(0.0, float(total_weight or 0.0))
    values: List[float] = [41.0, 40.0, 32.0, 28.0]
    if total >= MIN_LOAD_TONS - 1e-9:
        min_trucks = max(1, int(math.ceil(total / MAX_LOAD_TONS - 1e-12)))
        max_trucks = max(1, int(math.floor(total / MIN_LOAD_TONS + 1e-12)))
        for truck_count in range(min_trucks, max_trucks + 1):
            avg = total / truck_count
            if MIN_LOAD_TONS - 1e-9 <= avg <= MAX_LOAD_TONS + 1e-9:
                values.append(avg)

    out: List[float] = []
    seen = set()
    for value in values:
        rounded = round(max(MIN_LOAD_TONS, min(MAX_LOAD_TONS, value)), 2)
        key = int(round(rounded * 100))
        if key in seen:
            continue
        seen.add(key)
        out.append(rounded)
    return out


def _quick_candidate_loads(items: List[dict], *, max_candidates: int = 20) -> List[Tuple[List[dict], float]]:
    """Generate a diverse, operations-aware set of strict-band candidate truck loads."""
    if _sum_weights(items) < MIN_LOAD_TONS - 1e-9:
        return []

    targets = _quick_candidate_targets(_sum_weights(items))
    candidates: List[Tuple[List[dict], float]] = []
    seen: set[Tuple[int, ...]] = set()

    def add(chosen: List[dict], weight: float) -> None:
        if not chosen or not (MIN_LOAD_TONS - 1e-9 <= weight <= MAX_LOAD_TONS + 1e-9):
            return
        sig = tuple(sorted(id(x) for x in chosen))
        if sig in seen:
            return
        seen.add(sig)
        candidates.append((chosen, round(weight, 6)))

    # Two whole-pool orderings give the subset reconstruction different, useful paths:
    # top/accessibility first and heavier-batch first.
    orderings = [
        sorted(items, key=_stack_order_key),
        sorted(items, key=lambda x: (-_as_float(x.get("weight")), _stack_order_key(x))),
    ]
    for ordered in orderings:
        for target in targets:
            chosen, weight = _quick_subset_for_target(ordered, target)
            add(chosen, weight)

    # Explicit one-bin candidates are essential because minimum NTL is objective #1,
    # but among equal residual outcomes One-Bin Ready must beat unnecessary rehandling.
    by_bin: Dict[str, List[dict]] = defaultdict(list)
    for item in items:
        b = _norm_bin(item.get("bin"))
        if b:
            by_bin[b].append(item)
    viable_bins = sorted(
        ((b, xs) for b, xs in by_bin.items() if _sum_weights(xs) >= MIN_LOAD_TONS - 1e-9),
        key=lambda kv: (-_sum_weights(kv[1]), -len(kv[1]), kv[0]),
    )[:5]
    for _bin_code, bin_items in viable_bins:
        ordered = sorted(bin_items, key=_stack_order_key)
        bin_targets = [41.0, 40.0, 32.0]
        bin_total = _sum_weights(bin_items)
        if MIN_LOAD_TONS <= bin_total <= MAX_LOAD_TONS:
            bin_targets.insert(0, bin_total)
        for target in bin_targets:
            chosen, weight = _quick_subset_for_target(ordered, target)
            add(chosen, weight)

    def operational_key(candidate: Tuple[List[dict], float]) -> Tuple[Any, ...]:
        chosen, weight = candidate
        bins = {_norm_bin(x.get("bin")) for x in chosen if _norm_bin(x.get("bin"))}
        one_bin = 1 if len(bins) == 1 else 0
        target = _choose_target_bin_for_lot(chosen)
        move_items = [x for x in chosen if _norm_bin(x.get("bin")) != target]
        move_weight = _sum_weights(move_items)
        nominal_gap = min(abs(weight - 32.0), abs(weight - 40.0))
        return (one_bin, -len(bins), -len(move_items), -round(move_weight, 6), -round(nominal_gap, 6), round(weight, 6))

    # Keep both operations-friendly and heavy candidates so the beam can trade one-bin
    # convenience against the stronger objective of eliminating residual NTL.
    ordered_ops = sorted(candidates, key=operational_key, reverse=True)
    ordered_weight = sorted(candidates, key=lambda c: c[1], reverse=True)
    result: List[Tuple[List[dict], float]] = []
    used = set()
    for candidate in ordered_ops + ordered_weight:
        sig = tuple(sorted(id(x) for x in candidate[0]))
        if sig in used:
            continue
        used.add(sig)
        result.append(candidate)
        if len(result) >= max_candidates:
            break
    return result


def _quick_plan_metrics(lots: List[Tuple[List[dict], float, float]]) -> Tuple[int, int, int, float, float]:
    one_bin_count = 0
    total_source_bins = 0
    movement_batches = 0
    movement_weight = 0.0
    nominal_deviation = 0.0
    for chosen, weight, _cap in lots:
        bins = {_norm_bin(x.get("bin")) for x in chosen if _norm_bin(x.get("bin"))}
        total_source_bins += len(bins)
        if len(bins) == 1:
            one_bin_count += 1
        target = _choose_target_bin_for_lot(chosen)
        for item in chosen:
            if _norm_bin(item.get("bin")) != target:
                movement_batches += 1
                movement_weight += max(0.0, _as_float(item.get("weight")))
        nominal_deviation += min(abs(weight - 32.0), abs(weight - 40.0))
    return one_bin_count, total_source_bins, movement_batches, movement_weight, nominal_deviation


def _quick_final_plan_score(
    lots: List[Tuple[List[dict], float, float]],
    remaining: List[dict],
) -> Tuple[Any, ...]:
    """Quick SO objective: minimum NTL first, then One-Bin / rehandling quality."""
    planned_weight = sum(weight for _chosen, weight, _cap in lots)
    one_bin, source_bins, move_batches, move_weight, nominal_dev = _quick_plan_metrics(lots)
    return (
        round(planned_weight, 6),                 # == minimum residual/NTL for a fixed pool
        one_bin,
        -source_bins,
        -move_batches,
        -round(move_weight, 6),
        -round(nominal_dev, 6),                  # only now prefer practical 32/40 targets
        len(lots),
        -round(_sum_weights(remaining), 6),
    )


def _quick_theoretical_loadable(weight: float) -> float:
    """Optimistic residual bound used only to keep promising beam states alive."""
    total = max(0.0, float(weight or 0.0))
    if total < MIN_LOAD_TONS - 1e-9:
        return 0.0
    max_trucks = int(math.floor(total / MIN_LOAD_TONS + 1e-12))
    return min(total, MAX_LOAD_TONS * max_trucks)


def _quick_beam_score(
    lots: List[Tuple[List[dict], float, float]],
    remaining: List[dict],
) -> Tuple[Any, ...]:
    planned_weight = sum(weight for _chosen, weight, _cap in lots)
    optimistic = planned_weight + _quick_theoretical_loadable(_sum_weights(remaining))
    one_bin, source_bins, move_batches, move_weight, nominal_dev = _quick_plan_metrics(lots)
    return (
        round(optimistic, 6),
        round(planned_weight, 6),
        one_bin,
        -source_bins,
        -move_batches,
        -round(move_weight, 6),
        -round(nominal_dev, 6),
    )


def _plan_quick_so_global_lots(
    candidates: List[dict],
    *,
    beam_width: int = 12,
    candidates_per_state: int = 20,
) -> Tuple[List[Tuple[List[dict], float, float]], List[dict]]:
    """Globally rebalance one Quick-SO pool before allowing any NTL remainder.

    The planner works on the *entire* eligible SO pool at once. It therefore avoids the
    old greedy pattern of freezing a heavy first truck and only afterwards discovering a
    small NTL remainder that could have been absorbed by redistributing whole batches.
    """
    items = list(candidates)
    if _sum_weights(items) < MIN_LOAD_TONS - 1e-9:
        return [], items

    max_depth = max(1, min(24, int(math.floor(_sum_weights(items) / MIN_LOAD_TONS + 1e-12))))
    states: List[Tuple[List[Tuple[List[dict], float, float]], List[dict]]] = [([], items)]
    terminal: List[Tuple[List[Tuple[List[dict], float, float]], List[dict]]] = []

    for _depth in range(max_depth):
        next_states: List[Tuple[List[Tuple[List[dict], float, float]], List[dict]]] = []
        for lots, remaining in states:
            options = _quick_candidate_loads(remaining, max_candidates=candidates_per_state)
            if not options:
                terminal.append((lots, remaining))
                continue
            for chosen, weight in options:
                chosen_ids = {id(x) for x in chosen}
                rem = [x for x in remaining if id(x) not in chosen_ids]
                nominal = truck_class_for_weight(weight)
                if nominal <= 0.0:
                    # Only approved-band weights should resolve to one of the two real vehicle
                    # labels. Keep the safety guard in case external constants change.
                    continue
                next_states.append((lots + [(chosen, weight, nominal)], rem))

        if not next_states:
            break

        # Same remaining material can be reached through different truck partitions. Keep
        # only the operationally best partition for that remaining signature.
        dedup: Dict[Tuple[int, ...], Tuple[List[Tuple[List[dict], float, float]], List[dict]]] = {}
        for state in next_states:
            signature = tuple(sorted(id(x) for x in state[1]))
            existing = dedup.get(signature)
            if existing is None or _quick_final_plan_score(state[0], state[1]) > _quick_final_plan_score(existing[0], existing[1]):
                dedup[signature] = state

        states = sorted(dedup.values(), key=lambda s: _quick_beam_score(s[0], s[1]), reverse=True)[:max(2, int(beam_width))]

        # If the strongest state has no residual material at all, objective #1 has reached
        # its absolute optimum. Continue only among zero-residual states to improve P1 / moves.
        zero_states = [s for s in states if _sum_weights(s[1]) <= 1e-9]
        if zero_states:
            terminal.extend(zero_states)
            break

    terminal.extend(states)
    if not terminal:
        return [], items
    best = max(terminal, key=lambda s: _quick_final_plan_score(s[0], s[1]))
    return best


def _build_quick_so_units_from_items(
    eligible_items: List[dict],
    zones: List[dict],
    *,
    max_units: int,
) -> dict:
    """Quick-SO-only builder. Existing dated-plan/global builders are left untouched."""
    _ = _bin_meta_map(zones)
    grouped = _group_candidates(eligible_items)
    units: List[dict] = []

    for _group_key, candidates in grouped.items():
        if not candidates:
            continue
        plan, remaining = _plan_quick_so_global_lots(candidates)
        for chosen, chosen_w, nominal in plan:
            cust, city = _display_customer_city(chosen)
            so_no = _display_so_nos(chosen)
            so_items = _display_so_items(chosen)
            tg = _type_group(chosen[0])
            bin_plan = _lot_bin_plan(chosen, lot_kind="CUSTOMER")
            bay = _bay_of_bin(bin_plan.get("target_bin")) or _bay_of_bin(chosen[0].get("bin")) or "OTHER"
            units.append({
                "customer": cust,
                "city": city,
                "SO_No": so_no,
                "so_no": so_no,
                "SO_ITEM": so_items,
                "so_item": so_items,
                "SO_ITEMS": so_items,
                "bay": bay,
                "type_group": tg,
                "dimension_class": _dimension_group(chosen[0]),
                "total_weight": round(chosen_w, 3),
                "target_tons": nominal,
                "utilization_pct": round((chosen_w / nominal) * 100.0, 1) if nominal else 0.0,
                "count": len(chosen),
                "items": _items_payload(chosen),
                "lot_kind": "CUSTOMER",
                **_lot_business_details(chosen),
                **bin_plan,
            })

        if remaining:
            rem_w = _sum_weights(remaining)
            cust, city = _display_customer_city(remaining)
            so_no = _display_so_nos(remaining)
            so_items = _display_so_items(remaining)
            tg = _type_group(remaining[0])
            bin_plan = _lot_bin_plan(remaining, lot_kind="CITY_REMAINDER")
            bay = _bay_of_bin(bin_plan.get("target_bin")) or _bay_of_bin(remaining[0].get("bin")) or "OTHER"
            units.append({
                "customer": cust,
                "city": city,
                "SO_No": so_no,
                "so_no": so_no,
                "SO_ITEM": so_items,
                "so_item": so_items,
                "SO_ITEMS": so_items,
                "bay": bay,
                "type_group": tg,
                "dimension_class": _dimension_group(remaining[0]),
                "total_weight": round(rem_w, 3),
                "target_tons": 0.0,
                "utilization_pct": 0.0,
                "count": len(remaining),
                "items": _items_payload(remaining),
                "lot_kind": "CITY_REMAINDER",
                "quick_global_residual": True,
                **_lot_business_details(remaining),
                **bin_plan,
            })

    def sort_key(u: dict):
        total_weight = _as_float(u.get("total_weight"))
        is_full = is_dispatchable_truck_weight(total_weight)
        one_bin = bool(is_full and u.get("single_bin_ready"))
        priority_group = 0 if one_bin else (1 if is_full else 2)
        return (
            priority_group,
            int(u.get("move_count") or len(u.get("move_suggestions") or [])),
            _as_float(u.get("move_weight")),
            -total_weight,
            _as_str(u.get("SO_No") or u.get("so_no")),
        )

    units.sort(key=sort_key)
    ready_dispatch_weight = round(_sum_weights(eligible_items), 3)
    full_units = [u for u in units if is_dispatchable_truck_weight(u.get("total_weight"))]
    full_weight = round(sum(_as_float(u.get("total_weight")) for u in full_units), 3)
    return {
        "units": units[:max_units],
        "source_summary": {
            "ready_dispatch_weight": ready_dispatch_weight,
            "ready_dispatch_batches": len(eligible_items),
            "planned_full_weight": full_weight,
            "unplanned_ready_weight": round(max(0.0, ready_dispatch_weight - full_weight), 3),
            "planned_ready_pct": round((full_weight / ready_dispatch_weight) * 100.0, 1) if ready_dispatch_weight else 0.0,
            "full_truck_loads_total": len(full_units),
        },
        "wip_opportunities": [],
    }


def build_quick_so_dispatch_from_bins(
    assigned_bins: Dict[str, List[dict]],
    zones: List[dict],
    selected_so_numbers: List[str],
    *,
    requested_capacity: Any,
    selected_customer_key: Any = "",
    reserved_batch_ids: Optional[set[str]] = None,
    max_units: int = 1,
    allow_short_with_odc: bool = False,
) -> dict:
    """Build one operator-requested truck from one or more explicitly selected SO Nos.

    SO No and SO_ITEM are not truck-pool boundaries in this manual workflow. Multiple
    selected SO Nos, including SOs from different selected customers, may share one truck
    only when they have the same Ship to party City. Only rows with live ``Status = FG`` and
    BATCH-V_PDTYPE of Plate / CTL Plate are considered.
    The result is either one whole-batch truck inside +/- 1.00 T of the operator-entered
    target or no truck; NTL is never created here.
    """
    del max_units  # retained in the signature for backward-compatible callers
    selected = {_norm_so_no(x) for x in (selected_so_numbers or []) if _norm_so_no(x)}
    nominal = normalize_requested_truck_capacity(requested_capacity)
    band_min, band_max = requested_truck_band(nominal)
    reserved = {_as_str(x).upper() for x in (reserved_batch_ids or set()) if _as_str(x)}
    eligible_items: List[dict] = []
    raw_selected_weight = 0.0
    raw_selected_batches = 0

    for item in _flatten_items(assigned_bins or {}):
        so_key = _norm_so_no(item.get("SO_No") or item.get("so_no"))
        if not so_key or so_key not in selected:
            continue
        raw_selected_weight += max(0.0, _as_float(item.get("weight")))
        raw_selected_batches += 1
        cls = _quick_material_classification(item, reserved_material_ids=reserved)
        if not cls.get("eligible"):
            continue
        copied = dict(item)
        copied["quick_so_authorized"] = True
        eligible_items.append(copied)

    payload = build_user_selected_truck_from_items(
        eligible_items,
        zones or [],
        sorted(selected, key=lambda v: (0, int(v)) if v.isdigit() else (1, v)),
        nominal,
        selected_customer_key=selected_customer_key,
        allow_short_with_odc=bool(allow_short_with_odc),
    )
    full_weight = _as_float((payload.get("source_summary") or {}).get("planned_full_weight"))
    eligible_weight = round(_sum_weights(eligible_items), 3)
    payload["quick_so"] = {
        "selected_so_numbers": sorted(selected, key=lambda v: (0, int(v)) if v.isdigit() else (1, v)),
        "allowed_pdtypes": ["CTL Plate", "Plate"],
        "fg_only": True,
        "fg_source_column": "Status",
        "requested_truck_capacity_t": nominal,
        "allowed_min_tons": band_min,
        "allowed_max_tons": band_max,
        "reserved_created_batches": len(reserved),
        "selected_live_rows_before_filters": raw_selected_batches,
        "selected_live_weight_before_filters": round(raw_selected_weight, 3),
        "eligible_batches": len(eligible_items),
        "eligible_weight": eligible_weight,
        "full_truck_weight": round(full_weight, 3),
        "unselected_weight": round(max(0.0, eligible_weight - full_weight), 3),
        "valid_load_found": bool(payload.get("units")),
        "optimizer": "USER_SELECTED_SINGLE_TRUCK",
        "odc_short_topup_enabled": bool(allow_short_with_odc),
        "odc_short_topup_used": bool((payload.get("source_summary") or {}).get("odc_short_topup_used")),
    }
    return payload


def _commercial_group_key(item: dict) -> Tuple[str, ...]:
    """Return the exact party/destination boundary used for multi-SO clubbing.

    Different SO Nos may share a truck only when ALL of these are identical:
      Sold to party Name, Sold to party, Ship to party Name, Ship to party,
      Ship to party City.

    Material type and vehicle class are appended by the caller. If any identity
    field is blank, the function deliberately falls back to the SO No so incomplete party
    master data can never cause unrelated orders to be merged.
    """
    sold_name = _norm_customer(item.get("sold_to_party_name"))
    sold_party = _norm_customer(item.get("sold_to_party"))
    ship_name = _norm_customer(item.get("ship_to_party_name"))
    ship_party = _norm_customer(item.get("ship_to_party"))
    ship_city = _norm_city(item.get("ship_to_party_city"))

    strict_fields = (sold_name, sold_party, ship_name, ship_party, ship_city)
    if all(strict_fields):
        return ("PARTY",) + strict_fields

    # Safe fallback: preserve the previous SO boundary when master data is not
    # complete enough to prove that two orders belong to the same destination.
    return (
        "SO_FALLBACK",
        _so_group_key(item),
        sold_name or _norm_customer(item.get("customer")),
        ship_city or _norm_city(item.get("CustomerCity")),
    )


def _dimension_group(item: dict) -> str:
    """Operational truck segregation key: Normal plates never mix with ODC plates.

    For dated Dispatch plans the uploaded ODC flag is validation context only, but
    safety wins: when either the live dimensions OR the plan identifies the plate
    as ODC, the batch is segregated as ODC.  Existing non-plan callers are unchanged.
    """
    live_class = _batch_dimension_class(item.get("length"), item.get("width"))
    plan_class = _as_str(item.get("plan_vehicle_type")).upper()
    if live_class == "ODC" or plan_class == "ODC":
        return "ODC"
    return "Normal"


def _planning_group_key(item: dict) -> Tuple[str, ...]:
    """Exact dispatch pool boundary without a bay restriction.

    Bay is intentionally NOT part of the truck-pool key. Material may combine across
    bays when the strict Sold-to / Ship-to identity, product type and Normal/ODC class
    are the same. For uploaded dated plans, SO No is the HARD truck-pool boundary while
    SO_ITEM is traceability only. Live FG from different SO Items of the same SO may therefore
    be combined in the same truck. The final target bin is still chosen explicitly and every batch
    that is not already there is shown as a Finishing movement.
    """
    commercial = _commercial_group_key(item)
    tg = _type_group(item)
    dim = _dimension_group(item)
    if _is_plan_authorised_item(item):
        so_no = _norm_so_no(item.get("SO_No") or item.get("so_no"))
        return commercial + ("PLAN_SO", so_no, tg, dim)
    return commercial + (tg, dim)


def _wip_candidate(item: dict) -> bool:
    """Return live rows explicitly marked WIP in the Google Sheet ``Status`` column."""
    if _as_str(item.get("status")).strip().upper() != "WIP":
        return False

    if _is_coil(item):
        return False
    if not _as_str(item.get("customer")) or not _as_str(item.get("CustomerCity")):
        return False
    if _as_str(item.get("status")).lower() == "dispatched":
        return False
    # WIP opportunities follow the same no-bay-boundary rule as ready FG. A real
    # storage bin is still required so Finishing has a physical location to act on.
    if not _norm_bin(item.get("bin")):
        return False
    return True


def _group_candidates(all_items: List[dict]) -> Dict[Tuple[str, ...], List[dict]]:
    """Group dispatch-ready FG by exact party/destination + type + dimension.

    Bay is not a grouping boundary. For non-plan (legacy) callers multiple SO Nos may
    combine only when Sold-to Name/ID + Ship-to Name/ID/City are identical; plan-authorised
    material is bounded by its SO No, not SO_ITEM (see _planning_group_key). Normal and ODC plates are
    deliberately placed in different pools so a Normal vehicle can never receive an
    ODC plate and vice versa.
    """
    g: Dict[Tuple[str, ...], List[dict]] = defaultdict(list)
    for it in all_items:
        if not _eligible(it):
            continue
        g[_planning_group_key(it)].append(it)

    for k in list(g.keys()):
        g[k].sort(key=_stack_order_key)
    return g

def _display_customer_city(items: List[dict]) -> Tuple[str, str]:
    if not items:
        return "", ""
    return _as_str(items[0].get("sold_to_party_name") or items[0].get("customer")), _as_str(items[0].get("ship_to_party_city") or items[0].get("CustomerCity"))


def _all_customer_names_label(items: List[dict]) -> str:
    """
    Build a display label containing ALL unique customer names present in `items`.
    Keeps first-seen order (top-first order already).
    """
    seen = set()
    names: List[str] = []
    for it in items or []:
        c = _as_str(it.get("customer"))
        if not c:
            continue
        key = _norm_customer(c)
        if key in seen:
            continue
        seen.add(key)
        names.append(c)
    # If somehow empty, keep a sane fallback
    return " + ".join(names) if names else "MIXED"


def _choose_target_bin_for_lot(lot_items: List[dict]) -> str:
    """Choose the ONE target loading bin for a selected truck load.

    Priority:
      1. highest selected tonnage already in the bin (minimizes movement weight),
      2. highest number of selected batches already in the bin,
      3. best top-of-stack sequence among those selected batches,
      4. stable bin-code tie breaker.
    """
    if not lot_items:
        return ""

    by_bin: Dict[str, List[dict]] = defaultdict(list)
    for it in lot_items:
        b = _norm_bin(it.get("bin"))
        if b:
            by_bin[b].append(it)

    if not by_bin:
        return ""

    def top_seq(bin_items: List[dict]) -> int:
        best = -10**9
        for x in bin_items:
            try:
                best = max(best, int(x.get("seq", 0)))
            except Exception:
                pass
        return best

    def selected_weight(bin_items: List[dict]) -> float:
        return sum(max(0.0, _as_float(x.get("weight"))) for x in bin_items)

    return sorted(
        by_bin.items(),
        key=lambda kv: (-selected_weight(kv[1]), -len(kv[1]), -top_seq(kv[1]), kv[0]),
    )[0][0]


def _suggest_consolidation_moves(lot_items: List[dict], *, lot_kind: str = "CUSTOMER") -> List[dict]:
    """Return batch-specific Finishing moves needed to create one loading bin.

    Bay is no longer a truck-lot boundary. If a selected load spans bays, every batch
    outside the chosen target bin is therefore shown explicitly, including cross-bay
    movement where required. If the selected load is already in one bin, the list is
    empty.
    """
    if not lot_items:
        return []

    target_bin = _choose_target_bin_for_lot(lot_items)
    if not target_bin:
        return []

    target_bay = _bay_of_bin(target_bin)
    moves: List[dict] = []
    for it in sorted(lot_items, key=_stack_order_key):
        from_bin = _norm_bin(it.get("bin"))
        if not from_bin or from_bin == target_bin:
            continue
        from_bay = _bay_of_bin(from_bin)
        plate_id = _as_str(it.get("plate_id") or it.get("item_id"))
        cross_bay = bool(from_bay and target_bay and from_bay != target_bay)
        moves.append({
            "plate_id": plate_id,
            "item_id": plate_id,
            "SO_No": _as_str(it.get("SO_No") or it.get("so_no")),
            "so_no": _as_str(it.get("SO_No") or it.get("so_no")),
            "SO_ITEM": _as_str(it.get("SO_ITEM") or it.get("so_item")),
            "so_item": _as_str(it.get("SO_ITEM") or it.get("so_item")),
            "weight": round(max(0.0, _as_float(it.get("weight"))), 3),
            "from_bin": from_bin,
            "to_bin": target_bin,
            "reason": (
                f"Move this selected batch from {from_bin} to {target_bin}"
                + (f" ({from_bay or 'current area'} -> {target_bay or 'target area'})" if cross_bay else "")
                + " so the complete suggested load is kept in one loading bin."
            ),
            "customer": _as_str(it.get("customer")),
            "city": _as_str(it.get("CustomerCity")),
            "from_bay": from_bay,
            "to_bay": target_bay,
            "cross_bay": cross_bay,
            "bay": target_bay,
            "type_group": _type_group(it),
            "SLocation": _as_str(it.get("SLocation")),
        })
    return moves


def _lot_bin_plan(lot_items: List[dict], *, lot_kind: str) -> Dict[str, Any]:
    """Create the one-bin operating plan carried by every suggested lot."""
    target_bin = _choose_target_bin_for_lot(lot_items)
    source_bins = sorted({_norm_bin(it.get("bin")) for it in lot_items if _norm_bin(it.get("bin"))})
    source_bays = sorted({_bay_of_bin(b) or "OTHER" for b in source_bins})
    moves = _suggest_consolidation_moves(lot_items, lot_kind=lot_kind)
    move_weight = sum(max(0.0, _as_float(m.get("weight"))) for m in moves)
    return {
        "target_bin": target_bin,
        "loading_bin": target_bin,
        "source_bins": source_bins,
        "source_bays": source_bays,
        "single_bin_ready": len(source_bins) == 1,
        "move_suggestions": moves,
        "move_count": len(moves),
        "move_weight": round(move_weight, 3),
    }

_packing_local = threading.local()


def _with_packing_cache(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        previous = getattr(_packing_local, "cache", None)
        if previous is not None:
            return fn(*args, **kwargs)
        _packing_local.cache = OrderedDict()
        try:
            return fn(*args, **kwargs)
        finally:
            del _packing_local.cache
    return run


def _memoize_pack_result(fn):
    @wraps(fn)
    def run(items, target, *, prefer_more_items=False, max_weight_override=None):
        cache = getattr(_packing_local, "cache", None)
        if cache is None:
            return fn(items, target, prefer_more_items=prefer_more_items,
                      max_weight_override=max_weight_override)
        # Order and object identity retain every original stack/tie-break rule.
        # Cache lifetime is one plan build; it cannot survive an inventory change.
        key = (tuple((id(it), _as_float(it.get("weight"))) for it in items),
               target, prefer_more_items, max_weight_override)
        result = cache.get(key)
        if result is None:
            chosen, weight, remaining = fn(
                items, target, prefer_more_items=prefer_more_items,
                max_weight_override=max_weight_override)
            result = (tuple(chosen), weight, tuple(remaining))
            cache[key] = result
            if len(cache) > 128:
                cache.popitem(last=False)
        else:
            cache.move_to_end(key)
        return list(result[0]), result[1], list(result[2])
    return run


@_memoize_pack_result
def _pack_lot_no_exceed(
    items: List[dict],
    target: float,
    *,
    prefer_more_items: bool = False,
    max_weight_override: Optional[float] = None,
) -> Tuple[List[dict], float, List[dict]]:
    """Best-fit 0/1 knapsack for a real 32 T or 40 T truck class.

    ``target`` is the real nominal vehicle capacity. The corresponding operating band
    comes from ``TRUCK_LOAD_BANDS`` and keeps the approved 31.00..33.00 T / 39.00..41.00 T overall
    optimization window. Complete batches remain indivisible. The DP chooses the
    heaviest valid whole-batch combination inside the requested class; equal-weight
    choices prefer higher/top-of-stack batches.
    """
    nominal = float(target or 0.0)
    band_min, band_max = _truck_band(nominal)
    if max_weight_override is not None:
        band_max = min(band_max, max(0.0, float(max_weight_override)))
    if band_max <= 0.0 or band_max + 1e-9 < band_min:
        return [], 0.0, list(items)

    candidates: List[Tuple[int, dict, float, int]] = []
    for original_index, it in enumerate(items):
        w = _as_float(it.get("weight"))
        if w <= 0 or w > band_max + 1e-9:
            continue
        units = max(1, int(math.ceil((w * 100.0) - 1e-9)))
        candidates.append((original_index, it, w, units))

    if not candidates:
        return [], 0.0, list(items)

    max_units = int(math.floor((band_max * 100.0) + 1e-9))
    # Keep the original sparse state map and its exact mask tie-breaking.  The
    # stored tuple carries the selected mask's accumulated weight, removing
    # the former O(states * candidates) scan used only to recover it.
    states: Dict[int, Tuple[int, float]] = {0: (0, 0.0)}
    n = len(candidates)
    for local_index, (_orig, _it, _w, units) in enumerate(candidates):
        bit = 1 << (n - 1 - local_index)
        # A snapshot retains the previous iteration's masks and weights. Each
        # source sum maps to one distinct destination sum, so sorting this
        # snapshot adds work without affecting selection or mask tie-breaking.
        for current_units, (mask, current_weight) in list(states.items()):
            new_units = current_units + units
            if new_units > max_units:
                continue
            new_mask = mask | bit
            old_state = states.get(new_units)
            old_mask = old_state[0] if old_state is not None else None
            if old_mask is None:
                states[new_units] = (new_mask, current_weight + _w)
            elif prefer_more_items:
                if new_mask.bit_count() > old_mask.bit_count() or (
                    new_mask.bit_count() == old_mask.bit_count() and new_mask > old_mask
                ):
                    states[new_units] = (new_mask, current_weight + _w)
            elif new_mask > old_mask:
                states[new_units] = (new_mask, current_weight + _w)

    chosen_mask = 0
    chosen_weight = 0.0
    best_item_score = None
    for packed_units in sorted(states.keys(), reverse=True):
        if packed_units == 0:
            continue
        mask, actual = states[packed_units]
        if actual + 1e-9 < band_min or actual > band_max + 1e-9:
            continue
        # Keep this combination inside the class requested by the caller.
        if truck_class_for_weight(actual) != nominal:
            continue
        if prefer_more_items:
            score = (mask.bit_count(), round(actual, 6), mask)
            if best_item_score is None or score > best_item_score:
                best_item_score = score
                chosen_mask = mask
                chosen_weight = actual
            continue
        chosen_mask = mask
        chosen_weight = actual
        break

    if not chosen_mask:
        return [], 0.0, list(items)

    chosen_original_indexes = set()
    chosen: List[dict] = []
    for local_index, (original_index, it, _w, _units) in enumerate(candidates):
        bit = 1 << (n - 1 - local_index)
        if chosen_mask & bit:
            chosen_original_indexes.add(original_index)
            chosen.append(it)

    remaining = [it for idx, it in enumerate(items) if idx not in chosen_original_indexes]
    return chosen, round(chosen_weight, 6), remaining

def _make_capacity_plan(total: float) -> List[float]:
    """Return the strongest aggregate plan for the approved 32 T / 40 T bands.

    The plan only decides how many truck slots to attempt. Exact batch combinations
    are still validated by ``_pack_lot_no_exceed``. Remainder outside the approved truck bands is not lost;
    the page layer later creates an NTL Suggested DO for it.
    """
    options = _capacity_plan_options(total, limit=1)
    return options[0] if options else []

def _sum_weights(items: List[dict]) -> float:
    total = 0
    for item in items:
        weight = _as_float(item.get("weight"))
        if weight > 0:
            total += weight
    return total


def _items_payload(items: List[dict]) -> List[dict]:
    out = []
    for it in items:
        length = it.get("length")
        width = it.get("width")
        length_m = it.get("length_m")
        width_m = it.get("width_m")
        if length_m is None:
            length_m = _dimension_meters(length)
        if width_m is None:
            width_m = _dimension_meters(width)
        out.append({
            "plate_id": _as_str(it.get("plate_id") or it.get("item_id")),
            "item_id": _as_str(it.get("plate_id") or it.get("item_id")),
            "PK_Mat_batch": _as_str(it.get("PK_Mat_batch")),
            "material_number": _as_str(it.get("material_number")),
            "SO_No": _as_str(it.get("SO_No") or it.get("so_no")),
            "so_no": _as_str(it.get("SO_No") or it.get("so_no")),
            "SO_ITEM": _as_str(it.get("SO_ITEM") or it.get("so_item")),
            "so_item": _as_str(it.get("SO_ITEM") or it.get("so_item")),
            "type": _as_str(it.get("type")),
            "BATCH-V_PDTYPE": _as_str(it.get("BATCH-V_PDTYPE") or it.get("product_type")),
            "product_type": _as_str(it.get("product_type") or it.get("BATCH-V_PDTYPE")),
            "bin": _norm_bin(it.get("bin")),
            "seq": it.get("seq", 0),
            "from_top": it.get("from_top"),
            "from_bottom": it.get("from_bottom"),
            "stack_total": it.get("stack_total"),
            "weight": it.get("weight"),
            "status": _as_str(it.get("status")),
            "FI_Rel_text": _as_str(it.get("FI_Rel_text")),
            "SBU_RelStatus": _as_str(it.get("SBU_RelStatus")),
            "Payment_Status": _as_str(it.get("Payment_Status") or it.get("payment_status")),
            "payment_status": _as_str(it.get("Payment_Status") or it.get("payment_status")),
            "CustomerCity": _as_str(it.get("CustomerCity")),
            "customer": _as_str(it.get("customer")),
            "sold_to_party_name": _as_str(it.get("sold_to_party_name")),
            "ship_to_party_name": _as_str(it.get("ship_to_party_name")),
            "ship_to_party_city": _as_str(it.get("ship_to_party_city")),
            "sold_to_party": _as_str(it.get("sold_to_party")),
            "ship_to_party": _as_str(it.get("ship_to_party")),
            "length": _as_str(length),
            "width": _as_str(width),
            "thickness": _as_str(it.get("thickness")),
            "length_m": round(float(length_m), 6) if length_m is not None else None,
            "width_m": round(float(width_m), 6) if width_m is not None else None,
            "dimension_class": _dimension_group(it),
            "dimension_data_complete": bool(length_m is not None and width_m is not None),
            "plan_vehicle_type": _as_str(it.get("plan_vehicle_type")),
            "plan_row_id": it.get("plan_row_id"),
            "plan_source_row": it.get("plan_source_row"),
            "plan_row_ids": list(it.get("plan_row_ids") or []),
            "plan_source_rows": list(it.get("plan_source_rows") or []),
            "plan_planned_weight": it.get("plan_planned_weight"),
            "plan_match_mode": _as_str(it.get("plan_match_mode")),
            "plan_format": _as_str(it.get("plan_format")),
            "explicit_plan_batch": bool(it.get("explicit_plan_batch")),
            "plan_requested_so_no": _as_str(it.get("plan_requested_so_no")),
            "plan_requested_so_item": _as_str(it.get("plan_requested_so_item")),
            "plan_fallback_note": _as_str(it.get("plan_fallback_note")),
            "pieces": _as_str(it.get("pieces")),
            "grade": _as_str(it.get("grade")),
            "bay": _bay_of_bin(it.get("bin")),
            "type_group": _type_group(it),
            "SLocation": _as_str(it.get("SLocation")),
        })
    return out



def _selected_signature(items: List[dict]) -> Tuple[str, ...]:
    vals = []
    for it in items or []:
        key = _as_str(it.get("plate_id") or it.get("item_id"))
        vals.append(key or f"OBJ:{id(it)}")
    return tuple(sorted(vals))


def _candidate_loads_for_class(
    items: List[dict],
    nominal_class: float,
    *,
    max_candidates: int = 6,
) -> List[Tuple[List[dict], float, float, List[dict]]]:
    """Return a compact set of useful candidate loads for fast look-ahead planning."""
    if not items:
        return []

    candidates: List[Tuple[List[dict], float, float, List[dict]]] = []
    seen = set()

    def add(chosen: List[dict], chosen_w: float, remaining2: List[dict]):
        if not chosen or truck_class_for_weight(chosen_w) != float(nominal_class):
            return
        sig = _selected_signature(chosen)
        if sig in seen:
            return
        seen.add(sig)
        candidates.append((chosen, round(chosen_w, 6), float(nominal_class), remaining2))

    # Two global views: heaviest fit and maximum-item fit.
    for prefer_more in (False, True):
        chosen, chosen_w, rem = _pack_lot_no_exceed(items, nominal_class, prefer_more_items=prefer_more)
        add(chosen, chosen_w, rem)

    # Only inspect the strongest few bins, avoiding one DP per bin on very large pools.
    by_bin: Dict[str, List[dict]] = defaultdict(list)
    for it in items:
        b = _norm_bin(it.get("bin"))
        if b:
            by_bin[b].append(it)
    band_min, _band_max = _truck_band(nominal_class)
    promising_bins = sorted(
        ((b, xs) for b, xs in by_bin.items() if _sum_weights(xs) >= band_min - 1e-9),
        key=lambda kv: (-len(kv[1]), -_sum_weights(kv[1]), kv[0]),
    )[:3]
    for _bin_code, bin_items in promising_bins:
        chosen, chosen_w, _ = _pack_lot_no_exceed(bin_items, nominal_class, prefer_more_items=True)
        if chosen:
            chosen_ids = {id(x) for x in chosen}
            rem = [x for x in items if id(x) not in chosen_ids]
            add(chosen, chosen_w, rem)

    # Two small exclude-one alternatives help avoid blocking the next truck.
    base = candidates[0][0] if candidates else []
    for excluded in base[:2]:
        reduced = [it for it in items if it is not excluded]
        chosen, chosen_w, _ = _pack_lot_no_exceed(reduced, nominal_class)
        if chosen:
            chosen_ids = {id(x) for x in chosen}
            rem = [x for x in items if id(x) not in chosen_ids]
            add(chosen, chosen_w, rem)

    def score(cand):
        chosen, chosen_w, nominal, _rem = cand
        bins = {_norm_bin(x.get("bin")) for x in chosen if _norm_bin(x.get("bin"))}
        one_bin = 1 if len(bins) == 1 else 0
        return (one_bin, len(chosen) if one_bin else 0, round(chosen_w, 6), len(chosen))

    # Preserve diversity: operationally best first, then heaviest candidates.
    ordered = sorted(candidates, key=score, reverse=True)
    heavy = sorted(candidates, key=lambda c: (c[1], c[2], len(c[0])), reverse=True)
    out = []
    seen2 = set()
    for cand in ordered + heavy:
        sig = _selected_signature(cand[0])
        if sig in seen2:
            continue
        seen2.add(sig)
        out.append(cand)
        if len(out) >= max_candidates:
            break
    return out


def _plan_state_score(
    lots: List[Tuple[List[dict], float, float]],
    remaining: List[dict],
    *,
    prioritize_capacity: bool = False,
) -> Tuple[Any, ...]:
    """Operational lexicographic objective for whole-pool planning.

    Legacy/global planning keeps the existing movement-first preference. Dated-plan
    material uses ``prioritize_capacity=True`` so the optimizer first maximizes the number
    of real 32/40 T trucks, then maximizes One-Bin Ready loads, minimizes source-bin spread
    and Finishing movement, and only after those operating priorities maximizes loaded
    tonnage / utilization. Thus a heavier multi-bin load cannot defeat an available P1
    one-bin load when both alternatives create the same number of valid trucks.
    """
    planned_weight = sum(x[1] for x in lots)
    truck_count = len(lots)
    capacity_deviation = sum(abs(float(weight) - float(cap)) for _selected, weight, cap in lots)
    one_bin_count = 0
    one_bin_items = 0
    movement_batches = 0
    movement_weight = 0.0

    for selected, _w, _cap in lots:
        bins = [_norm_bin(x.get("bin")) for x in selected if _norm_bin(x.get("bin"))]
        unique_bins = set(bins)
        if len(unique_bins) == 1:
            one_bin_count += 1
            one_bin_items += len(selected)
            continue
        if unique_bins:
            target = _choose_target_bin_for_lot(selected)
            for item in selected:
                if _norm_bin(item.get("bin")) != target:
                    movement_batches += 1
                    movement_weight += max(0.0, _as_float(item.get("weight")))

    remainder = _sum_weights(remaining)
    if prioritize_capacity:
        # Dated-plan operational priority:
        #   1. maximize the number of valid real truck loads,
        #   2. maximize One-Bin Ready (P1) loads,
        #   3. minimize the total number of source bins used across the loads,
        #   4. minimize Finishing batch movements,
        #   5. minimize Finishing movement tonnage,
        #   6. only then maximize loaded tonnage / vehicle utilization.
        #
        # This keeps an additional valid truck more important than convenience, but
        # prevents a heavier multi-bin load from defeating an available one-bin load
        # when both alternatives create the same number of trucks.
        total_source_bins = 0
        for selected, _w, _cap in lots:
            total_source_bins += len({
                _norm_bin(x.get("bin")) for x in selected if _norm_bin(x.get("bin"))
            })
        return (
            truck_count,
            one_bin_count,
            -total_source_bins,
            -movement_batches,
            -round(movement_weight, 6),
            round(planned_weight, 6),
            -round(capacity_deviation, 6),
            one_bin_items,
            -round(remainder, 6),
        )
    return (
        one_bin_count,
        truck_count,
        -movement_batches,
        -round(movement_weight, 6),
        round(planned_weight, 6),
        one_bin_items,
        -round(remainder, 6),
    )


def _capacity_plan_options(total: float, *, limit: int = 6) -> List[List[float]]:
    """Return useful combinations of the real 32 T and 40 T truck classes.

    The overall physical optimization window remains 31.00..33.00 T / 39.00..41.00 T per truck, but
    every planned slot is now explicitly a 32 T or 40 T vehicle. Several combinations
    are returned because whole-batch indivisibility can make the nominally closest
    capacity mix impossible; the downstream packer evaluates the practical alternatives.
    """
    total = max(0.0, float(total or 0.0))
    if total < MIN_LOAD_TONS - 1e-9:
        return []

    max_trucks = int(math.floor((total + 1e-9) / MIN_LOAD_TONS))
    options: List[Tuple[Tuple[Any, ...], List[float]]] = []
    seen: set[Tuple[float, ...]] = set()

    for trucks in range(max_trucks, 0, -1):
        for n40 in range(trucks, -1, -1):
            n32 = trucks - n40
            sequence = [40.0] * n40 + [32.0] * n32
            min_physical = sum(_truck_band(cap)[0] for cap in sequence)
            max_physical = sum(_truck_band(cap)[1] for cap in sequence)
            if total + 1e-9 < min_physical:
                continue

            potential = min(total, max_physical)
            remainder = max(0.0, total - max_physical)
            nominal_total = (40.0 * n40) + (32.0 * n32)
            nominal_gap = abs(nominal_total - total)
            # Prefer covered tonnage, then more valid trucks, then the nominal capacity
            # mix closest to the material pool, then less residual tonnage.
            score = (
                round(potential, 6),
                trucks,
                -round(nominal_gap, 6),
                -round(remainder, 6),
                n40,
            )
            signature = tuple(sequence)
            if signature not in seen:
                seen.add(signature)
                options.append((score, sequence))

    options.sort(key=lambda x: x[0], reverse=True)
    return [sequence for _score, sequence in options[:limit]]

def _best_single_bin_candidate(items: List[dict], nominal: float, max_weight: float) -> Tuple[List[dict], float, List[dict]]:
    """Return a strong valid one-bin candidate without scanning the whole yard repeatedly."""
    band_min, _ = _truck_band(nominal)
    by_bin: Dict[str, List[dict]] = defaultdict(list)
    for it in items:
        b = _norm_bin(it.get("bin"))
        if b:
            by_bin[b].append(it)
    viable = [(b, xs) for b, xs in by_bin.items() if _sum_weights(xs) >= band_min - 1e-9]
    if not viable:
        return [], 0.0, list(items)
    # Inspect a few strongest bins. Ranking by weight first minimizes the chance that
    # an easy one-bin truck is missed; batch count remains the next tie-breaker.
    viable.sort(key=lambda kv: (-_sum_weights(kv[1]), -len(kv[1]), kv[0]))
    best = None
    for bin_code, bin_items in viable[:4]:
        chosen, chosen_w, _ = _pack_lot_no_exceed(
            bin_items, nominal, prefer_more_items=True, max_weight_override=max_weight
        )
        if not chosen or truck_class_for_weight(chosen_w) != nominal:
            continue
        chosen_ids = {id(x) for x in chosen}
        rem = [x for x in items if id(x) not in chosen_ids]
        score = (len(chosen), round(chosen_w, 6), -len(bin_items), bin_code)
        if best is None or score > best[0]:
            best = (score, chosen, chosen_w, rem)
    if best is None:
        return [], 0.0, list(items)
    _score, chosen, chosen_w, rem = best
    return chosen, chosen_w, rem

def _pack_capacity_sequence(
    items: List[dict],
    sequence: List[float],
    *,
    prefer_one_bin: bool = False,
) -> Tuple[List[Tuple[List[dict], float, float]], List[dict]]:
    """Pack a class sequence while reserving minimum tonnage for later trucks."""
    remaining = list(items)
    lots: List[Tuple[List[dict], float, float]] = []
    for idx, nominal in enumerate(sequence):
        total_remaining = _sum_weights(remaining)
        rest_sequence = sequence[idx + 1:]
        minimum_after = sum(_truck_band(cap)[0] for cap in rest_sequence)
        band_min, band_max = _truck_band(nominal)
        effective_max = min(band_max, max(0.0, total_remaining - minimum_after))
        if effective_max + 1e-9 < band_min:
            break

        if prefer_one_bin:
            one_chosen, one_w, one_rem = _best_single_bin_candidate(remaining, nominal, effective_max)
            if one_chosen:
                chosen, chosen_w, rem2 = one_chosen, one_w, one_rem
            else:
                chosen, chosen_w, rem2 = _pack_lot_no_exceed(
                    remaining, nominal, max_weight_override=effective_max
                )
        else:
            chosen, chosen_w, rem2 = _pack_lot_no_exceed(
                remaining, nominal, max_weight_override=effective_max
            )

        if not chosen or truck_class_for_weight(chosen_w) != nominal:
            break
        lots.append((chosen, chosen_w, nominal))
        remaining = rem2
    return lots, remaining


@_with_packing_cache
def _plan_maximum_full_lots(
    candidates: List[dict],
    *,
    beam_width: int = 0,
    candidates_per_class: int = 0,
) -> Tuple[List[Tuple[List[dict], float, float]], List[dict]]:
    """Plan real 32/40 T truck loads, using the approved 31-33 T / 39-41 T operating bands."""
    del beam_width, candidates_per_class
    items = list(candidates)
    total = _sum_weights(items)
    best: Tuple[List[Tuple[List[dict], float, float]], List[dict]] = ([], items)
    prioritize_capacity = any(_is_plan_authorised_item(x) for x in items)

    for sequence in _capacity_plan_options(total, limit=6):
        for prefer_one_bin in (True, False):
            state = _pack_capacity_sequence(items, sequence, prefer_one_bin=prefer_one_bin)
            if _plan_state_score(state[0], state[1], prioritize_capacity=prioritize_capacity) > _plan_state_score(
                best[0], best[1], prioritize_capacity=prioritize_capacity
            ):
                best = state

    if not best[0]:
        one_bin = _best_single_bin_full_lot(items)
        if one_bin[0]:
            chosen, chosen_w, cap, rem = one_bin
            best = ([(chosen, chosen_w, cap)], rem)
        else:
            for cap in CAPS:
                chosen, chosen_w, rem = _pack_lot_no_exceed(items, cap)
                if chosen and truck_class_for_weight(chosen_w) == cap:
                    best = ([(chosen, chosen_w, cap)], rem)
                    break
    return best

def _best_single_bin_full_lot(remaining: List[dict]) -> Tuple[List[dict], float, float, List[dict]]:
    """Prefer a valid approved truck combination that is already in ONE bin."""
    total_w = _sum_weights(remaining)
    if total_w < MIN_LOAD_TONS - 1e-9:
        return [], 0.0, 0.0, list(remaining)

    by_bin: Dict[str, List[dict]] = defaultdict(list)
    for it in remaining:
        b = _norm_bin(it.get("bin"))
        if b:
            by_bin[b].append(it)

    preferred_plan = _make_capacity_plan(total_w)
    capacity_order: List[float] = []
    for cap in preferred_plan + list(CAPS):
        cap = float(cap)
        if cap not in capacity_order:
            capacity_order.append(cap)

    for nominal_class in capacity_order:
        options = []
        band_min, _band_max = _truck_band(nominal_class)
        for bin_code, bin_items in by_bin.items():
            if _sum_weights(bin_items) < band_min - 1e-9:
                continue
            chosen, chosen_w, _bin_remaining = _pack_lot_no_exceed(
                bin_items, nominal_class, prefer_more_items=True
            )
            if not chosen or truck_class_for_weight(chosen_w) != nominal_class:
                continue
            # Operations preference: when several one-bin loads are valid, use
            # the one containing the maximum number of selected batches/items.
            options.append((len(chosen), chosen_w, bin_code, chosen))

        if options:
            options.sort(key=lambda x: (-x[0], -x[1], x[2]))
            _item_count, chosen_w, _bin_code, chosen = options[0]
            chosen_ids = {id(x) for x in chosen}
            remaining2 = [x for x in remaining if id(x) not in chosen_ids]
            return chosen, round(chosen_w, 6), nominal_class, remaining2

    return [], 0.0, 0.0, list(remaining)


def _pick_next_full_lot(remaining: List[dict]) -> Tuple[List[dict], float, float, List[dict]]:
    """Select the next approved truck load while keeping One-Bin Ready first.

    The physical optimization window is 31.00..33.00 T / 39.00..41.00 T, mapped to real 32 T / 40 T vehicles. Complete batches are
    never split. Any positive residual outside the approved truck bands is later surfaced as an NTL.
    """
    total_w = _sum_weights(remaining)
    if total_w < MIN_LOAD_TONS - 1e-9:
        return [], 0.0, 0.0, list(remaining)

    one_bin = _best_single_bin_full_lot(remaining)
    if one_bin[0]:
        return one_bin

    plan = _make_capacity_plan(total_w)
    preferred = plan[0] if plan else None
    capacity_order: List[float] = []
    if preferred is not None:
        capacity_order.append(float(preferred))
    for cap in plan[1:] if plan else []:
        cap = float(cap)
        if cap not in capacity_order:
            capacity_order.append(cap)
    for cap in CAPS:
        cap = float(cap)
        if cap not in capacity_order:
            capacity_order.append(cap)

    evaluated = []
    for nominal_class in capacity_order:
        chosen, chosen_w, remaining2 = _pack_lot_no_exceed(remaining, nominal_class)
        if not chosen or truck_class_for_weight(chosen_w) != nominal_class:
            continue
        evaluated.append((nominal_class, chosen, chosen_w, remaining2))
        if preferred is not None and nominal_class == float(preferred):
            return chosen, chosen_w, nominal_class, remaining2

    if not evaluated:
        return [], 0.0, 0.0, list(remaining)

    evaluated.sort(key=lambda x: (-x[2], -x[0]))
    nominal_class, chosen, chosen_w, remaining2 = evaluated[0]
    return chosen, chosen_w, nominal_class, remaining2

def _build_customer_lots_for_group(
    candidates: List[dict],
    *,
    target_caps: Tuple[float, ...] = CAPS,
    prepared_plan: Optional[Tuple[List[Tuple[List[dict], float, float]], List[dict]]] = None,
) -> Tuple[List[dict], List[dict]]:
    """Build the maximum practical set of full trucks for one strict planning pool."""
    del target_caps
    plan, remaining = prepared_plan or _plan_maximum_full_lots(list(candidates))
    lots: List[dict] = []

    for chosen, chosen_w, cap in plan:
        cust, city = _display_customer_city(chosen)
        so_no = _display_so_nos(chosen)
        so_items = _display_so_items(chosen)
        tg = _type_group(chosen[0])
        bin_plan = _lot_bin_plan(chosen, lot_kind="CUSTOMER")
        bay = _bay_of_bin(bin_plan.get("target_bin")) or _bay_of_bin(chosen[0].get("bin")) or "OTHER"
        lots.append({
            "customer": cust,
            "city": city,
            "SO_No": so_no,
            "so_no": so_no,
            "SO_ITEM": so_items,
            "so_item": so_items,
            "SO_ITEMS": so_items,
            "bay": bay,
            "type_group": tg,
            "dimension_class": _dimension_group(chosen[0]),
            "total_weight": round(chosen_w, 3),
            "target_tons": cap,
            "utilization_pct": round((chosen_w / cap) * 100.0, 1) if cap else 0.0,
            "count": len(chosen),
            "items": _items_payload(chosen),
            "lot_kind": "CUSTOMER",
            **_lot_business_details(chosen),
            **bin_plan,
        })

    return lots, list(remaining)


def _build_city_clubbed_lots(
    leftovers: List[dict],
) -> Tuple[List[dict], List[dict]]:
    """Re-check leftovers only inside the same exact party/destination/dimension pool."""
    lots: List[dict] = []
    remaining_all: List[dict] = []

    by_key: Dict[Tuple[str, ...], List[dict]] = defaultdict(list)
    for it in leftovers:
        if not _eligible(it):
            continue
        by_key[_planning_group_key(it)].append(it)

    for key in by_key:
        by_key[key].sort(key=_stack_order_key)

    for _key, items in by_key.items():
        if not items:
            continue
        full, pool = _build_customer_lots_for_group(items)
        lots.extend(full)
        if pool:
            rem_w = _sum_weights(pool)
            cust, city_disp = _display_customer_city(pool)
            so_no = _display_so_nos(pool)
            so_items = _display_so_items(pool)
            tg = _type_group(pool[0])
            bin_plan = _lot_bin_plan(pool, lot_kind="CITY_REMAINDER")
            bay = _bay_of_bin(bin_plan.get("target_bin")) or _bay_of_bin(pool[0].get("bin")) or "OTHER"
            lots.append({
                "customer": cust,
                "city": city_disp,
                "SO_No": so_no,
                "so_no": so_no,
                "SO_ITEM": so_items,
                "so_item": so_items,
                "SO_ITEMS": so_items,
                "bay": bay,
                "type_group": tg,
                "dimension_class": _dimension_group(pool[0]),
                "total_weight": round(rem_w, 3),
                "target_tons": 0.0,
                "utilization_pct": 0.0,
                "count": len(pool),
                "items": _items_payload(pool),
                "lot_kind": "CITY_REMAINDER",
                **_lot_business_details(pool),
                **bin_plan,
            })
            remaining_all.extend(pool)

    return lots, remaining_all


def _build_wip_opportunities(
    all_items: List[dict],
    ready_groups: Dict[Tuple[str, ...], List[dict]],
    *,
    max_opportunities: int = 80,
    prepared_ready_plans: Optional[Dict[Tuple[str, ...], Tuple[List[Tuple[List[dict], float, float]], List[dict]]]] = None,
) -> List[dict]:
    """Show WIP batches that, once finished, unlock additional valid 32 T / 40 T truck loads."""
    wip_groups: Dict[Tuple[str, ...], List[dict]] = defaultdict(list)
    for it in all_items:
        if _wip_candidate(it):
            wip_groups[_planning_group_key(it)].append(it)
    for items in wip_groups.values():
        items.sort(key=_stack_order_key)

    opportunities: List[dict] = []
    for group_key, ready_items in ready_groups.items():
        wip_items = wip_groups.get(group_key) or []
        if not ready_items or not wip_items:
            continue

        current_prepared = (prepared_ready_plans or {}).get(group_key)
        if current_prepared is None:
            current_plan, current_remaining = _plan_maximum_full_lots(ready_items)
        else:
            current_plan, current_remaining = current_prepared
        potential_plan, potential_remaining = _plan_maximum_full_lots(list(ready_items) + list(wip_items))
        current_weight = sum(x[1] for x in current_plan)
        potential_weight = sum(x[1] for x in potential_plan)
        current_count = len(current_plan)
        potential_count = len(potential_plan)
        if potential_weight <= current_weight + 1e-6 and potential_count <= current_count:
            continue

        wip_ids = {id(x) for x in wip_items}
        selected_wip_raw: List[dict] = []
        seen_ids = set()
        for selected, _w, _cap in potential_plan:
            for it in selected:
                if id(it) not in wip_ids or id(it) in seen_ids:
                    continue
                seen_ids.add(id(it))
                selected_wip_raw.append(it)
        if not selected_wip_raw:
            continue

        exemplar = ready_items[0] if ready_items else wip_items[0]
        all_for_display = list(ready_items) + list(selected_wip_raw)
        selected_payload = _items_payload(selected_wip_raw)
        for row in selected_payload:
            row["wip_action"] = "Finish until live Status becomes FG"

        potential_loads = []
        for selected, weight, cap in potential_plan:
            used_wip = sum(1 for x in selected if id(x) in wip_ids)
            potential_loads.append({
                "truck_class_tons": cap,
                "weight": round(weight, 3),
                "wip_batches_used": used_wip,
                "single_bin_ready": len({_norm_bin(x.get("bin")) for x in selected if _norm_bin(x.get("bin"))}) == 1,
            })

        opportunities.append({
            "opportunity_id": "",
            "customer": _as_str(exemplar.get("sold_to_party_name") or exemplar.get("customer")),
            "city": _as_str(exemplar.get("ship_to_party_city") or exemplar.get("CustomerCity")),
            "sold_to_party_name": _as_str(exemplar.get("sold_to_party_name")),
            "sold_to_party": _as_str(exemplar.get("sold_to_party")),
            "ship_to_party_name": _as_str(exemplar.get("ship_to_party_name")),
            "ship_to_party": _as_str(exemplar.get("ship_to_party")),
            "ship_to_party_city": _as_str(exemplar.get("ship_to_party_city")),
            "bay": _bay_of_bin(exemplar.get("bin")),
            "vehicle_type": _dimension_group(exemplar),
            "ready_fg_weight": round(_sum_weights(ready_items), 3),
            "current_planned_weight": round(current_weight, 3),
            "current_incomplete_weight": round(_sum_weights(current_remaining), 3),
            "current_truck_count": current_count,
            "potential_planned_weight": round(potential_weight, 3),
            "potential_truck_count": potential_count,
            "additional_trucks": max(0, potential_count - current_count),
            "additional_planned_weight": round(max(0.0, potential_weight - current_weight), 3),
            "selected_wip_weight": round(_sum_weights(selected_wip_raw), 3),
            "selected_wip_count": len(selected_wip_raw),
            "wip_available_weight": round(_sum_weights(wip_items), 3),
            "wip_available_count": len(wip_items),
            "so_numbers": _display_so_nos(all_for_display),
            "selected_wip_so_item_weights": _so_item_weight_breakdown(selected_wip_raw),
            "wip_items": selected_payload,
            "potential_truck_loads": potential_loads,
            "note": "Complete the highlighted WIP batches until the live Status column becomes FG. Re-run Dispatch after Status updates to create the additional DO(s).",
        })

    opportunities.sort(key=lambda x: (
        -int(x.get("additional_trucks") or 0),
        -_as_float(x.get("additional_planned_weight")),
        _as_float(x.get("selected_wip_weight")),
        _as_str(x.get("customer")).lower(),
    ))
    for idx, opp in enumerate(opportunities[:max_opportunities], 1):
        opp["opportunity_id"] = f"WIP-{idx:02d}"
    return opportunities[:max_opportunities]


def build_dispatch_suggestions_from_items(
    all_items: List[dict],
    zones: List[dict],
    *,
    max_units: int = 200,
    include_wip_opportunities: bool = True,
) -> dict:
    """Build real 32 T / 40 T truck lots from an already-authorised material universe.

    This is the plan-driven entry point. The caller controls which live yard rows
    are authorised by the dated Finishing plan. FI/Payment are informational only;
    the plan-aware FG rule, whole-batch selection, One-Bin priority and Normal/ODC
    rules are reused. Bay is not a truck-pool boundary.
    """
    _ = _bin_meta_map(zones)
    grouped = _group_candidates(all_items)

    units: List[dict] = []
    all_leftovers: List[dict] = []
    prepared_ready_plans = {}
    for group_key, candidates in grouped.items():
        if not candidates:
            continue
        prepared_plan = _plan_maximum_full_lots(list(candidates))
        prepared_ready_plans[group_key] = prepared_plan
        lots, leftovers = _build_customer_lots_for_group(candidates, prepared_plan=prepared_plan)
        units.extend(lots)
        all_leftovers.extend(leftovers)

    if all_leftovers:
        mixed_lots, _unused = _build_city_clubbed_lots(all_leftovers)
        units.extend(mixed_lots)

    kind_rank = {"CUSTOMER": 0, "CITY_MIXED": 1, "CITY_REMAINDER": 2}

    def sort_key(u: dict):
        total_weight = _as_float(u.get("total_weight"))
        target = _as_float(u.get("target_tons"))
        is_full = target >= MIN_CAP - 1e-9 and is_dispatchable_truck_weight(total_weight)
        one_bin = bool(is_full and u.get("single_bin_ready"))
        priority_group = 0 if one_bin else (1 if is_full else 2)
        move_count = int(u.get("move_count") or len(u.get("move_suggestions") or []))
        return (
            priority_group, 0 if one_bin else move_count, _as_float(u.get("move_weight")),
            kind_rank.get(u.get("lot_kind"), 9), -total_weight, -int(u.get("count", 0)),
            _as_str(u.get("city")).lower(), _as_str(u.get("customer")).lower(),
            _as_str(u.get("SO_No") or u.get("so_no")).lower(), _as_str(u.get("bay")),
            _as_str(u.get("dimension_class") or u.get("vehicle_type")),
        )

    units.sort(key=sort_key)
    all_full_units = [
        u for u in units
        if is_dispatchable_truck_weight(u.get("total_weight"))
    ]
    ready_items = [it for it in all_items if _eligible(it)]
    ready_dispatch_weight = round(_sum_weights(ready_items), 3)
    planned_full_weight = round(sum(_as_float(u.get("total_weight")) for u in all_full_units), 3)
    wip_opportunities = _build_wip_opportunities(
        all_items, grouped, prepared_ready_plans=prepared_ready_plans
    ) if include_wip_opportunities else []
    return {
        "units": units[:max_units],
        "source_summary": {
            "ready_dispatch_weight": ready_dispatch_weight,
            "ready_dispatch_batches": len(ready_items),
            "planned_full_weight": planned_full_weight,
            "unplanned_ready_weight": round(max(0.0, ready_dispatch_weight - planned_full_weight), 3),
            "planned_ready_pct": round((planned_full_weight / ready_dispatch_weight) * 100.0, 1) if ready_dispatch_weight else 0.0,
            "full_truck_loads_total": len(all_full_units),
        },
        "wip_opportunities": wip_opportunities,
    }


def build_dispatch_suggestions(
    assigned_bins: Dict[str, List[dict]],
    zones: List[dict],
    target_tons: float = 32.0,
    max_units: int = 200,
) -> dict:
    """Backward-compatible global builder used by older callers.

    The new Dispatch page no longer calls this global-yard path when there is no
    dated plan, but keeping it intact prevents unrelated integrations from breaking.
    """
    _ = target_tons
    all_items = _flatten_items(assigned_bins)
    return build_dispatch_suggestions_from_items(
        all_items, zones, max_units=max_units, include_wip_opportunities=True
    )


def _format_tons(value: Any) -> str:
    """Return a clean tons display without unnecessary trailing zeroes."""
    n = _as_float(value)
    txt = f"{n:.3f}".rstrip("0").rstrip(".")
    return txt if txt else "0"


def _as_int(value: Any) -> int:
    try:
        s = _as_str(value).replace(",", "")
        if not s:
            return 0
        return int(float(s))
    except Exception:
        return 0


def _generate_local_dispatch_summary(payload: dict) -> str:
    """
    Deterministic local Python summary for dispatch suggestions.
    No external API, no Gemini key, no network call.
    """
    units = payload.get("units") or []

    if not units:
        return (
            "Local Dispatch Summary\n"
            "No dispatch suggestions are available right now. There are no eligible truck/NTL or remainder lots to show."
        )

    total_lots = len(units)
    total_items = sum(_as_int(u.get("count")) for u in units)
    total_weight = sum(_as_float(u.get("total_weight")) for u in units)

    full_truck_lots = [u for u in units if is_dispatchable_truck_weight(u.get("total_weight"))]
    remainder_lots = [u for u in units if not is_dispatchable_truck_weight(u.get("total_weight"))]
    customer_lots = [u for u in units if _as_str(u.get("lot_kind")) == "CUSTOMER"]
    mixed_lots = [u for u in units if _as_str(u.get("lot_kind")) == "CITY_MIXED"]

    move_lots = [u for u in units if u.get("move_suggestions")]
    move_count = sum(len(u.get("move_suggestions") or []) for u in units)

    city_stats: Dict[str, dict] = defaultdict(lambda: {"lots": 0, "items": 0, "weight": 0.0})
    bay_stats: Dict[str, dict] = defaultdict(lambda: {"lots": 0, "items": 0, "weight": 0.0})

    for u in units:
        city = _as_str(u.get("city")) or "UNKNOWN"
        bay = _as_str(u.get("bay")) or "UNKNOWN"
        count = _as_int(u.get("count"))
        weight = _as_float(u.get("total_weight"))

        city_stats[city]["lots"] += 1
        city_stats[city]["items"] += count
        city_stats[city]["weight"] += weight

        bay_stats[bay]["lots"] += 1
        bay_stats[bay]["items"] += count
        bay_stats[bay]["weight"] += weight

    top_cities = sorted(
        city_stats.items(),
        key=lambda kv: (-kv[1]["lots"], -kv[1]["weight"], kv[0].lower()),
    )[:6]
    bay_rows = sorted(
        bay_stats.items(),
        key=lambda kv: (kv[0] == "UNKNOWN", kv[0]),
    )

    lines: List[str] = []
    lines.append("Local Dispatch Summary")
    lines.append(
        f"Total suggested lots: {total_lots} | Items: {total_items} | Total weight: {_format_tons(total_weight)} tons."
    )
    lines.append(
        f"Full truck lots ready: {len(full_truck_lots)} | Customer lots: {len(customer_lots)} | "
        f"Mixed city lots: {len(mixed_lots)} | Remainder lots: {len(remainder_lots)}."
    )

    if top_cities:
        city_text = "; ".join(
            f"{city}: {stats['lots']} lots, {stats['items']} items, {_format_tons(stats['weight'])} tons"
            for city, stats in top_cities
        )
        lines.append(f"Top destination cities: {city_text}.")

    if bay_rows:
        bay_text = "; ".join(
            f"{bay}: {stats['lots']} lots, {_format_tons(stats['weight'])} tons"
            for bay, stats in bay_rows
        )
        lines.append(f"Bay-wise load: {bay_text}.")

    if move_count > 0:
        lines.append(
            f"Movement attention: {move_count} Finishing consolidation moves are suggested across {len(move_lots)} lots."
        )
    else:
        lines.append("Movement attention: No Finishing consolidation moves are required for the current suggestions.")

    priority_units = sorted(
        units,
        key=lambda u: (
            0 if (
                _as_float(u.get("target_tons")) >= MIN_CAP - 1e-9
                and is_dispatchable_truck_weight(u.get("total_weight"))
                and bool(u.get("single_bin_ready"))
            ) else (
                1 if _as_float(u.get("target_tons")) >= MIN_CAP - 1e-9
                and is_dispatchable_truck_weight(u.get("total_weight")) else 2
            ),
            int(u.get("move_count") or len(u.get("move_suggestions") or [])),
            -_as_float(u.get("total_weight")),
            -_as_int(u.get("count")),
            _as_str(u.get("city")).lower(),
            _as_str(u.get("customer")).lower(),
        ),
    )[:5]

    if priority_units:
        priority_text_parts: List[str] = []
        for u in priority_units:
            so_no = _as_str(u.get("SO_No") or u.get("so_no")) or "-"
            so_item = _as_str(u.get("SO_ITEM") or u.get("so_item")) or "-"
            city = _as_str(u.get("city")) or "UNKNOWN"
            customer = _as_str(u.get("customer")) or "UNKNOWN"
            bay = _as_str(u.get("bay")) or "-"
            target = _as_float(u.get("target_tons"))
            target_label = f"{int(truck_class_for_weight(u.get("total_weight")) or 0)}T truck" if is_dispatchable_truck_weight(u.get("total_weight")) else "NTL/remainder"
            priority_text_parts.append(
                f"SO(s) {so_no} / Item(s) {so_item}, {customer}, {city}, {bay}, {_format_tons(u.get('total_weight'))} tons ({target_label})"
            )
        lines.append("Priority lots: " + "; ".join(priority_text_parts) + ".")

    if remainder_lots:
        lines.append(
            "Review note: Remainder lots cannot form a real 32 T / 40 T truck inside the approved 28-41 T optimization window; Dispatch planning may surface eligible residuals as NTL."
        )

    return "\n".join(lines)

def _suggestion_cache_key(max_units: int) -> tuple:
    return (yard_google_sheets.get_source_version(), max(1, min(int(max_units or 200), 2000)))

def _build_and_publish_dispatch_suggestions(get_active_bin_entries, zones_provider, max_units: int, key: tuple) -> dict:
    started = time.perf_counter()
    assigned_bins = _get_dispatch_assigned_bins(get_active_bin_entries)
    assigned_at = time.perf_counter()
    zones = zones_provider() if zones_provider else []
    zones_at = time.perf_counter()
    payload = build_dispatch_suggestions(assigned_bins=assigned_bins, zones=zones, target_tons=32.0, max_units=max_units)
    built_at = time.perf_counter()
    with _suggestion_payload_cache_lock:
        _suggestion_payload_cache[key] = copy.deepcopy(payload)
        _suggestion_payload_cache.move_to_end(key)
        while len(_suggestion_payload_cache) > _SUGGESTION_PAYLOAD_CACHE_MAX:
            _suggestion_payload_cache.popitem(last=False)
    LOG.info(
        "PERF dispatch_suggestions cache_build source_version=%s assigned_bins=%.3fs zones=%.3fs compute=%.3fs publish=%.3fs total=%.3fs",
        key[0], assigned_at - started, zones_at - assigned_at, built_at - zones_at,
        time.perf_counter() - built_at, time.perf_counter() - started,
    )
    return payload

def _cached_dispatch_suggestions(get_active_bin_entries, zones_provider, max_units: int, *, prewarm: bool = False) -> dict:
    max_units = max(1, min(int(max_units or 200), 2000))
    key = _suggestion_cache_key(max_units)
    with _suggestion_payload_cache_lock:
        cached = _suggestion_payload_cache.get(key)
        if cached is not None:
            _suggestion_payload_cache.move_to_end(key)
            LOG.debug("PERF dispatch_suggestions cache_hit source_version=%s", key[0])
            return copy.deepcopy(cached)
        stale = copy.deepcopy(next(reversed(_suggestion_payload_cache.values()))) if _suggestion_payload_cache else None
    # With a previous valid payload, normal readers use true stale-while-
    # revalidate: elect at most one background builder and return immediately.
    if stale is not None and not prewarm:
        if _suggestion_payload_build_lock.acquire(blocking=False):
            LOG.info("PERF dispatch_suggestions cache_miss source_version=%s stale_served=1 build_started=1", key[0])
            def _bg_refresh():
                try:
                    _build_and_publish_dispatch_suggestions(get_active_bin_entries, zones_provider, max_units, key)
                except Exception as exc:
                    print(f"⚠️ Dispatch suggestions background refresh failed: {exc}")
                finally:
                    _suggestion_payload_build_lock.release()
            threading.Thread(target=_bg_refresh, name="dispatch-suggestions-refresh", daemon=True).start()
        return stale

    # True cold start: startup prewarming normally owns this path. If a request
    # beats the prewarmer there is no safe previous business payload to return,
    # so preserve the existing response contract and perform the one cold build.
    with _suggestion_payload_build_lock:
        with _suggestion_payload_cache_lock:
            cached = _suggestion_payload_cache.get(key)
            if cached is not None:
                _suggestion_payload_cache.move_to_end(key)
                return copy.deepcopy(cached)
        LOG.info("PERF dispatch_suggestions cache_miss source_version=%s stale_served=0 build_started=1", key[0])
        return _build_and_publish_dispatch_suggestions(get_active_bin_entries, zones_provider, max_units, key)


def register_dispatch_suggestions_api(
    app,
    *,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
    zones_provider: Callable[[], List[dict]],
):
    """
    Registers:
      GET /api/dispatch_suggestions
      GET /api/dispatch_suggestions_ai  <-- local Python summary endpoint kept for frontend compatibility
    Query params (optional):
      - max_units=200
    """
    
    # ---------------- STANDARD ENDPOINT ----------------
    @app.get("/api/dispatch_suggestions")
    def api_dispatch_suggestions():
        try:
            max_units = int(request.args.get("max_units") or 200)
        except Exception:
            max_units = 200

        payload = _cached_dispatch_suggestions(get_active_bin_entries, zones_provider, max_units)
        return jsonify(payload)

    # ---------------- LOCAL SUMMARY ENDPOINT ----------------
    @app.get("/api/dispatch_suggestions_ai")
    def api_dispatch_suggestions_ai():
        """
        Route name is kept unchanged so the existing frontend does not break.
        The summary is generated locally in Python and never calls Gemini or any AI API.
        """
        try:
            max_units = int(request.args.get("max_units") or 200)
        except Exception:
            max_units = 200

        payload = _cached_dispatch_suggestions(get_active_bin_entries, zones_provider, max_units)

        local_summary = _generate_local_dispatch_summary(payload)

        # Existing frontend reads ai_summary, so keep the key for compatibility.
        # The value is now generated fully locally by Python, with no external API call.
        payload["ai_summary"] = local_summary
        payload["local_summary"] = local_summary

        return jsonify(payload)

    def prewarm_dispatch_suggestions(max_units: int = 200):
        return _cached_dispatch_suggestions(get_active_bin_entries, zones_provider, max_units, prewarm=True)

    return prewarm_dispatch_suggestions
