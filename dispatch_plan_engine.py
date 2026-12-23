from __future__ import annotations

"""Date-wise Finishing-plan parser and reconciliation engine for Dispatch.

The uploaded plan is the authority for dispatch demand.  Live SAP/yard rows remain
authoritative for batch, weight, bin, status, FI, payment, dimensions and movement.
This module deliberately contains no Flask routes, SQLite writes, WhatsApp or PDF
code; those stay in dispatch.py.
"""

import csv
import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import dispatch_suggestions_citywise as dispatch_core

MAX_PLAN_FILE_BYTES = 15 * 1024 * 1024
SUPPORTED_EXTENSIONS = {".csv", ".xlsx", ".xls"}


def _clean(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).replace("\xa0", " ").strip().split())


def _norm_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _clean(value).lower())


def _norm_code(value: Any) -> str:
    raw = _clean(value).upper()
    if not raw:
        return ""
    raw = re.sub(r"\.0+$", "", raw)
    compact = re.sub(r"[^A-Z0-9]+", "", raw)
    if compact.isdigit():
        return compact.lstrip("0") or "0"
    return compact


def _norm_so(value: Any) -> str:
    return dispatch_core._norm_so_no(value)


def _norm_item(value: Any) -> str:
    return dispatch_core._norm_so_item(value)


def _norm_text(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _clean(value).lower())


def _as_float(value: Any) -> float:
    try:
        raw = _clean(value).replace(",", "")
        return float(raw) if raw else 0.0
    except Exception:
        return 0.0


def _batch_id(item: Dict[str, Any]) -> str:
    return _clean(item.get("plate_id") or item.get("item_id") or item.get("Batch") or item.get("batch"))


def _allocation_id(item: Dict[str, Any]) -> str:
    """Return a stable row identity even when SAP publishes a placeholder Batch.

    Values such as ``WAB`` can legitimately repeat for different SO/items. Using the
    Batch field alone would make the first row consume every later WAB row. The exact
    SO/item, material, bin and weight keep those physical records separate while still
    collapsing a repeated source record.
    """
    return "|".join([
        _batch_id(item),
        _norm_so(item.get("SO_No") or item.get("so_no")),
        _norm_item(item.get("SO_ITEM") or item.get("so_item")),
        _clean(item.get("material_number") or item.get("Material Number")).upper(),
        dispatch_core._norm_bin(item.get("bin")),
        f"{dispatch_core._as_float(item.get('weight')):.3f}",
    ])


def _vehicle_type_from_plan(value: Any) -> str:
    text = _clean(value).upper()
    if not text or text in {"0", "N", "NO", "NORMAL", "FALSE"}:
        return "Normal"
    if text in {"1", "Y", "YES", "ODC", "TRUE"}:
        return "ODC"
    try:
        return "ODC" if float(text) != 0 else "Normal"
    except Exception:
        return "ODC" if "ODC" in text else "Normal"


ALIASES: Dict[str, Tuple[str, ...]] = {
    "sold_to_code": (
        "Sold to Party Code", "Sold To Party Code", "Sold to Party", "Sold To Party", "Sold-to Party",
    ),
    "ship_to_code": (
        "Ship To Party Code", "Ship to Party Code", "Ship To Party", "Ship to Party", "Ship-to Party",
    ),
    "sold_to_name": (
        "Sold 2 Party", "Customer / Sold-to Name", "Customer", "Sold-to Name", "Sold To Name", "Sold to party Name",
    ),
    "ship_to_name": (
        "Ship To Party Name", "Ship-to Name", "Ship To Name", "Ship to party Name",
    ),
    "city": (
        "Ship to Party City", "Destination City", "Ship-to City", "Ship To City", "City",
    ),
    "odc": ("ODC", "Vehicle Type"),
    "product": ("Product", "Product Type"),
    # Canonical dispatch quantity.  Older plan layouts supply it through these columns.
    # NOTE: _map_headers() re-points "planned_weight" to "Vehicle to be placed" whenever that
    # column exists in a non-Batch-Details file (see there), so Total_Plan never controls
    # dispatch demand in the full Logistics export.
    "planned_weight": (
        # Existing plan formats
        "Total", "Plan Qty", "Planned Qty", "Planned Tonnage", "Total Qty", "Plan Weight",
        # Power BI / Logistics exports (used ONLY when no "Vehicle to be placed" column exists)
        "Total_Plan", "Total Plan", "TotalPlan",
    ),
    # "Vehicle to be placed" is the authoritative dispatch demand for the full Logistics
    # export.  It is also the quantity column of the Batch Details layout, which keeps its own
    # parsing path (batch_plan_weight + explicit Batch Ids).
    "batch_plan_weight": ("Vehicle to be Placed", "Vehicle to be placed"),
    "batch_id": ("Batch Id", "Batch ID", "Batch", "Batch No"),
    "storage_location": ("SLocation", "Storage Location"),
    "so_no": ("SO", "SO ", "SO No", "Sales Order", "Sales Order No", "Sales Order Number"),
    "so_item": ("line Item", "Line Item", "SO Item", "SO_ITEM", "Sales Order Item"),
    "piece_weight": ("Piece Weight", "Piece Wt", "Unit Weight"),
}

REQUIRED_FIELDS = {"sold_to_code", "ship_to_code", "product", "planned_weight", "so_no", "so_item"}
BATCH_DETAILS_REQUIRED_FIELDS = {"so_no", "so_item", "batch_plan_weight", "batch_id"}
_ALIAS_INDEX: Dict[str, str] = {}
for field, names in ALIASES.items():
    for name in names:
        _ALIAS_INDEX[_norm_header(name)] = field


def _map_headers(headers: Sequence[Any]) -> Dict[str, int]:
    result: Dict[str, int] = {}
    for idx, raw in enumerate(headers):
        canonical = _ALIAS_INDEX.get(_norm_header(raw))
        if canonical and canonical not in result:
            result[canonical] = idx
    # Dispatch quantity authority.
    # The full Logistics export contains BOTH "Vehicle to be placed" and "Total_Plan".
    # "Vehicle to be placed" is the authoritative dispatch demand: it becomes the single
    # canonical ``planned_weight`` used downstream (reconciliation, batch ceiling, Suggested
    # DOs).  Total_Plan is never used as a fallback, maximum or sum.  Layouts without a
    # "Vehicle to be placed" column keep their existing quantity column, and the Batch
    # Details layout (which also carries a Batch Id column) keeps its own parsing path.
    if "batch_plan_weight" in result and "batch_id" not in result:
        result["planned_weight"] = result["batch_plan_weight"]
    return result


def _total_plan_column(headers: Sequence[Any]) -> str:
    """Name of a Total_Plan style column, kept for diagnostics only (never used for demand)."""
    for raw in headers:
        if _norm_header(raw) in {"totalplan"}:
            return _clean(raw)
    return ""


def _read_csv(path: str) -> Tuple[List[Any], List[List[Any]], str]:
    raw = open(path, "rb").read()
    text = None
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    rows = list(csv.reader(text.splitlines()))
    if not rows:
        raise ValueError("The uploaded CSV is empty.")
    best_idx = 0
    best_score = -1
    for idx, possible_header in enumerate(rows[:8]):
        mapped = _map_headers(possible_header)
        score = len(mapped)
        if score > best_score:
            best_idx, best_score = idx, score
        if REQUIRED_FIELDS.issubset(mapped) or BATCH_DETAILS_REQUIRED_FIELDS.issubset(mapped):
            best_idx = idx
            break
    return rows[best_idx], rows[best_idx + 1 :], "CSV"


def _read_xlsx(path: str) -> Tuple[List[Any], List[List[Any]], str]:
    try:
        import openpyxl  # type: ignore
    except ImportError as exc:
        raise ValueError("Excel .xlsx support needs the openpyxl package.") from exc
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        best: Optional[Tuple[List[Any], List[List[Any]], str, int]] = None
        for ws in wb.worksheets:
            values = [list(row) for row in ws.iter_rows(values_only=True)]
            if not values:
                continue
            scan = values[:8]
            for idx, possible_header in enumerate(scan):
                mapped = _map_headers(possible_header)
                score = len(mapped)
                if best is None or score > best[3]:
                    best = (possible_header, values[idx + 1 :], ws.title, score)
                if REQUIRED_FIELDS.issubset(mapped) or BATCH_DETAILS_REQUIRED_FIELDS.issubset(mapped):
                    return possible_header, values[idx + 1 :], ws.title
        if best is None:
            raise ValueError("The uploaded workbook has no readable rows.")
        return best[0], best[1], best[2]
    finally:
        wb.close()


def _read_xls(path: str) -> Tuple[List[Any], List[List[Any]], str]:
    try:
        import xlrd  # type: ignore
    except ImportError as exc:
        raise ValueError("Legacy .xls files are not enabled on this server. Save the plan as .xlsx or .csv.") from exc
    book = xlrd.open_workbook(path, on_demand=True)
    try:
        best = None
        for sheet in book.sheets():
            values = [sheet.row_values(i) for i in range(sheet.nrows)]
            for idx, possible_header in enumerate(values[:8]):
                mapped = _map_headers(possible_header)
                score = len(mapped)
                if best is None or score > best[3]:
                    best = (possible_header, values[idx + 1 :], sheet.name, score)
                if REQUIRED_FIELDS.issubset(mapped) or BATCH_DETAILS_REQUIRED_FIELDS.issubset(mapped):
                    return possible_header, values[idx + 1 :], sheet.name
        if best is None:
            raise ValueError("The uploaded workbook has no readable rows.")
        return best[0], best[1], best[2]
    finally:
        book.release_resources()


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_plan_file(path: str, original_filename: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        raise ValueError("Uploaded plan file was not found on the server.")
    size = os.path.getsize(path)
    if size <= 0:
        raise ValueError("The uploaded plan is empty.")
    if size > MAX_PLAN_FILE_BYTES:
        raise ValueError("The uploaded plan is too large. Maximum allowed size is 15 MB.")

    ext = os.path.splitext(original_filename or path)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError("Unsupported plan file. Please upload .xlsx or .csv.")
    if ext == ".csv":
        headers, data_rows, sheet_name = _read_csv(path)
    elif ext == ".xlsx":
        headers, data_rows, sheet_name = _read_xlsx(path)
    else:
        headers, data_rows, sheet_name = _read_xls(path)

    header_map = _map_headers(headers)
    is_batch_details = BATCH_DETAILS_REQUIRED_FIELDS.issubset(header_map)
    required_fields = BATCH_DETAILS_REQUIRED_FIELDS if is_batch_details else REQUIRED_FIELDS
    missing = sorted(required_fields - set(header_map))
    if missing:
        friendly = {
            "sold_to_code": "Sold to Party Code", "ship_to_code": "Ship To Party Code",
            "product": "Product", "planned_weight": "Vehicle to be placed (or Total / Planned Qty)",
            "so_no": "SO", "so_item": "Line Item / SO Item",
            "batch_plan_weight": "Vehicle to be Placed", "batch_id": "Batch Id",
        }
        raise ValueError("Required plan column(s) not found: " + ", ".join(friendly.get(x, x) for x in missing) + ".")

    accepted: List[Dict[str, Any]] = []
    # Retained in the stats payload for backward compatibility. Uploaded plan
    # material is no longer excluded by Product/type, so this remains zero.
    ignored_non_plate = 0
    ignored_zero_plan = 0
    invalid_rows: List[Dict[str, Any]] = []
    rows_read = 0

    def cell(row: Sequence[Any], field: str) -> Any:
        idx = header_map.get(field)
        return row[idx] if idx is not None and idx < len(row) else None

    if is_batch_details:
        grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for offset, row in enumerate(data_rows, start=2):
            if not row or not any(_clean(x) for x in row):
                continue
            rows_read += 1
            so_no = _norm_so(cell(row, "so_no"))
            so_item = _norm_item(cell(row, "so_item"))
            batch_id = _clean(cell(row, "batch_id"))
            planned_weight = _as_float(cell(row, "batch_plan_weight"))
            if so_no == "TOTAL" and not so_item and not batch_id:
                continue
            if planned_weight <= 0:
                ignored_zero_plan += 1
                continue
            if not so_no or not so_item or not batch_id:
                invalid_rows.append({
                    "source_row": offset,
                    "reason": "SO, SO Item and Batch Id are required for positive Vehicle to be Placed quantity.",
                })
                continue
            key = (so_no, so_item)
            group = grouped.setdefault(key, {
                "source_row": offset,
                "product": "Plate",
                "sold_to_code": "",
                "ship_to_code": "",
                "sold_to_name": _clean(cell(row, "sold_to_name")),
                "ship_to_name": _clean(cell(row, "ship_to_name")),
                "city": "",
                "odc": "Normal",
                "so_no": so_no,
                "so_item": so_item,
                "planned_weight": round(planned_weight, 3),
                "piece_weight": 0.0,
                "explicit_batch_ids": [],
                "plan_format": "BATCH_DETAILS",
                "match_status": "PENDING",
                "match_detail": {},
            })
            # The export repeats the same plan quantity on every batch line. Keep one
            # quantity per SO/item and retain every distinct listed Batch Id.
            group["planned_weight"] = max(_as_float(group.get("planned_weight")), round(planned_weight, 3))
            if batch_id not in group["explicit_batch_ids"]:
                group["explicit_batch_ids"].append(batch_id)

        accepted = list(grouped.values())
    else:
        for offset, row in enumerate(data_rows, start=2):
            if not row or not any(_clean(x) for x in row):
                continue
            rows_read += 1
            product = _clean(cell(row, "product"))
            so_no = _norm_so(cell(row, "so_no"))
            so_item = _norm_item(cell(row, "so_item"))
            sold_to_code = _norm_code(cell(row, "sold_to_code"))
            ship_to_code = _norm_code(cell(row, "ship_to_code"))
            planned_weight = _as_float(cell(row, "planned_weight"))
            # Power BI/Logistics exports can end with a grand-total formula row.
            # It is report metadata, not a material demand line.
            if not product and not so_no and not so_item and not sold_to_code and not ship_to_code:
                continue
            # Full Power BI / Logistics exports legitimately contain rows whose dispatch
            # quantity ("Vehicle to be placed", or the older plan quantity column) is zero.
            # They are not dispatch demand - even when Total_Plan is positive - so ignore
            # them rather than reporting them as malformed plan rows.
            if planned_weight <= 0:
                ignored_zero_plan += 1
                continue
            if not so_no or not so_item or not sold_to_code or not ship_to_code:
                invalid_rows.append({
                    "source_row": offset,
                    "reason": "SO, SO Item, Sold-to code and Ship-to code are required for positive plan tonnage.",
                })
                continue
            accepted.append({
                "source_row": offset,
                "product": product or "Material",
                "sold_to_code": sold_to_code,
                "ship_to_code": ship_to_code,
                "sold_to_name": _clean(cell(row, "sold_to_name")),
                "ship_to_name": _clean(cell(row, "ship_to_name")),
                "city": _clean(cell(row, "city")),
                "odc": _vehicle_type_from_plan(cell(row, "odc")),
                "so_no": so_no,
                "so_item": so_item,
                "planned_weight": round(planned_weight, 3),
                "piece_weight": round(_as_float(cell(row, "piece_weight")), 3),
                "match_status": "PENDING",
                "match_detail": {},
            })

    if not accepted:
        raise ValueError("No valid positive-quantity plan rows were found in this file.")

    if is_batch_details:
        quantity_column = _clean(headers[header_map["batch_plan_weight"]])
    else:
        quantity_column = _clean(headers[header_map["planned_weight"]]) if header_map.get("planned_weight") is not None else ""
    quantity_from_vehicle_to_be_placed = (
        not is_batch_details
        and header_map.get("planned_weight") is not None
        and header_map.get("planned_weight") == header_map.get("batch_plan_weight")
    )

    return {
        "rows": accepted,
        "stats": {
            "rows_read": rows_read,
            "plate_rows_accepted": len(accepted),
            "material_rows_accepted": len(accepted),
            "non_plate_rows_ignored": ignored_non_plate,
            "zero_plan_rows_ignored": ignored_zero_plan,
            "invalid_rows": len(invalid_rows),
            "invalid_row_details": invalid_rows[:50],
            "sheet_name": sheet_name,
            "plan_format": "BATCH_DETAILS" if is_batch_details else "STANDARD",
            # Traceability only: which column supplied the canonical planned_weight.
            "quantity_column": quantity_column,
            "quantity_source": "VEHICLE_TO_BE_PLACED" if (is_batch_details or quantity_from_vehicle_to_be_placed) else "PLAN_QUANTITY_COLUMN",
            "total_plan_column_ignored": _total_plan_column(headers) if quantity_from_vehicle_to_be_placed else "",
            "file_size": size,
        },
        "file_hash": file_sha256(path),
        "headers": [_clean(x) for x in headers],
        "header_map": header_map,
    }


def _commercial_exact(plan_row: Dict[str, Any], item: Dict[str, Any]) -> bool:
    sold = _norm_code(item.get("sold_to_party"))
    ship = _norm_code(item.get("ship_to_party"))
    return bool(sold and ship and sold == _norm_code(plan_row.get("sold_to_code")) and ship == _norm_code(plan_row.get("ship_to_code")))


def _sort_for_plan_selection(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_bin_weight: Dict[str, float] = defaultdict(float)
    for it in items:
        by_bin_weight[dispatch_core._norm_bin(it.get("bin"))] += max(0.0, dispatch_core._as_float(it.get("weight")))
    return sorted(
        items,
        key=lambda it: (
            -by_bin_weight.get(dispatch_core._norm_bin(it.get("bin")), 0.0),
            dispatch_core._norm_bin(it.get("bin")),
            dispatch_core._stack_order_key(it),
            _batch_id(it),
        ),
    )


def choose_whole_batches_under_ceiling(items: Sequence[Dict[str, Any]], ceiling_tons: float) -> List[Dict[str, Any]]:
    """Choose complete batches with total weight <= demand ceiling.

    A 0.001 T DP is used for normal planning sizes so a batch whose three-decimal
    SAP weight exactly equals the uploaded plan is never rejected by rounding. Items are ordered by bin
    concentration first so equal-weight alternatives naturally preserve One-Bin
    opportunities.  Large exceptional pools fall back to a safe first-fit selection.
    """
    ceiling = max(0.0, float(ceiling_tons or 0.0))
    ordered = [x for x in _sort_for_plan_selection(items) if dispatch_core._as_float(x.get("weight")) > 0]
    if not ordered or ceiling <= 0:
        return []
    cap_units = int(math.floor(ceiling * 1000.0 + 1e-9))
    if cap_units <= 0:
        return []

    if len(ordered) > 220 or cap_units > 250000:
        chosen: List[Dict[str, Any]] = []
        used = 0.0
        for item in ordered:
            w = dispatch_core._as_float(item.get("weight"))
            if used + w <= ceiling + 1e-9:
                chosen.append(item)
                used += w
        return chosen

    candidates: List[Tuple[Dict[str, Any], int]] = []
    for item in ordered:
        w = dispatch_core._as_float(item.get("weight"))
        units = max(1, int(math.ceil((w * 1000.0) - 1e-9)))
        if units <= cap_units and w <= ceiling + 1e-9:
            candidates.append((item, units))
    if not candidates:
        return []

    states: Dict[int, int] = {0: 0}
    n = len(candidates)
    for idx, (_item, units) in enumerate(candidates):
        bit = 1 << idx
        for current, mask in list(states.items())[::-1]:
            new = current + units
            if new > cap_units or new in states:
                continue
            states[new] = mask | bit
    best_units = max(states)
    mask = states[best_units]
    chosen = [item for idx, (item, _units) in enumerate(candidates) if mask & (1 << idx)]
    actual = sum(dispatch_core._as_float(x.get("weight")) for x in chosen)
    if actual <= ceiling + 1e-9:
        return chosen

    # Rounding guard: remove lightest items until the real total is inside ceiling.
    chosen.sort(key=lambda x: dispatch_core._as_float(x.get("weight")))
    while chosen and sum(dispatch_core._as_float(x.get("weight")) for x in chosen) > ceiling + 1e-9:
        chosen.pop(0)
    return chosen


def _truck_capacity_sequence_for_demand(demand_tons: float) -> List[float]:
    """Return the smallest real 32/40 T nominal-capacity mix covering plan demand.

    The uploaded plan remains the demand authority. This helper does not authorize all
    live material; it only decides how many real vehicle slots are needed to cover that
    demand before whole-batch optimization. Example: 34 T -> [40], 41 T -> [40], 64 T -> [32, 32],
    70 T -> [40, 32].
    """
    demand = max(0.0, float(demand_tons or 0.0))
    if demand <= 0.0:
        return []

    max_trucks = int(math.ceil(demand / 28.0)) + 2
    best: Optional[Tuple[Tuple[float, int, float, int], List[float]]] = None
    for trucks in range(1, max_trucks + 1):
        for n40 in range(trucks, -1, -1):
            n32 = trucks - n40
            sequence = [40.0] * n40 + [32.0] * n32
            physical_ceiling = sum(dispatch_core.allowed_max_for_class(cap) for cap in sequence)
            if physical_ceiling + 1e-9 < demand:
                continue
            nominal_total = (40.0 * n40) + (32.0 * n32)
            # Use the smallest physical whole-batch ceiling that can cover the demand;
            # then prefer fewer vehicles and the nominal capacity mix closest to demand.
            key = (
                round(physical_ceiling - demand, 6),
                trucks,
                round(abs(nominal_total - demand), 6),
                -n40,
            )
            if best is None or key < best[0]:
                best = (key, sequence)
    return best[1] if best else []


def _truck_authorization_ceiling_for_demand(demand_tons: float) -> Tuple[float, List[float]]:
    """Return the physical whole-batch ceiling for the real truck mix covering demand.

    A 32 T vehicle may optimize between 28 and 32 T; a 40 T vehicle may optimize above
    32 and up to 41 T. The extra operating tolerance is used only to complete practical
    whole-batch loads. For standard dated plans, any live-FG SO Item under the same SO No
    may participate; SO_ITEM remains traceability only.
    """
    sequence = _truck_capacity_sequence_for_demand(demand_tons)
    if not sequence:
        return max(0.0, float(demand_tons or 0.0)), []
    ceiling = sum(dispatch_core.allowed_max_for_class(cap) for cap in sequence)
    return round(ceiling, 6), sequence


def _plan_row_key(row: Dict[str, Any]) -> Tuple[str, str, str, str]:
    return (
        _norm_so(row.get("so_no")), _norm_item(row.get("so_item")),
        _norm_code(row.get("sold_to_code")), _norm_code(row.get("ship_to_code")),
    )


def reconcile_plan_rows(
    plan_rows: Sequence[Dict[str, Any]],
    assigned_bins: Dict[str, List[dict]],
    *,
    reserved_batch_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Reconcile plan rows against the live yard and authorise physical batches.

    SO No is the HARD physical material-selection boundary for dated-plan truck completion.
    SO_ITEM is traceability only: live FG from different SO Items of the same SO No may be
    combined. If the requested SO No is not present in the live yard the row is NOT_FOUND -
    a different SO is never substituted, even when Sold-to, Ship-to, destination or dimensions
    are identical.

    Plan DEMAND (the uploaded quantity of each row) remains authoritative. The optimizer may
    extend the whole-batch selection only up to the physical ceiling of the smallest real
    32 T / 40 T vehicle mix that covers that demand, so a 34 T plan can use live FG from any
    SO Item under the same SO No to build a fuller practical truck instead of stopping at 34 T.
    The complete same-SO candidate universe is still returned separately as
    ``same_so_available`` for reference. Normal and ODC material are never mixed.

    FG is taken from the live Google Sheet ``Status`` column only. The uploaded plan
    authorizes demand but never converts a non-FG live row into FG.
    """
    all_items = dispatch_core._flatten_items(assigned_bins)
    # SO No is the physical-selection boundary. SO Item is deliberately NOT part of the key.
    by_so: Dict[str, List[dict]] = defaultdict(list)
    for item in all_items:
        so_key = _norm_so(item.get("SO_No") or item.get("so_no"))
        if so_key:
            by_so[so_key].append(item)
    # Commercial identities (Sold-to, Ship-to, destination) proven by each SO's plan rows.
    identity_by_so: Dict[str, set] = defaultdict(set)

    reserved_batches = {_clean(x) for x in (reserved_batch_ids or []) if _clean(x)}
    used_allocations: set[str] = set()

    def _is_used(item: Dict[str, Any]) -> bool:
        return _batch_id(item) in reserved_batches or _allocation_id(item) in used_allocations
    authorized_items: List[Dict[str, Any]] = []
    wip_opportunities: List[Dict[str, Any]] = []
    matched_unique: Dict[str, Dict[str, Any]] = {}
    row_results_by_index: Dict[int, Dict[str, Any]] = {}

    indexed_rows = list(enumerate(plan_rows))
    # Rows whose SO exists in the live yard are processed first, in upload order.
    indexed_rows.sort(
        key=lambda pair: (
            0 if by_so.get(_norm_so(pair[1].get("so_no"))) else 1,
            pair[0],
        )
    )

    def _identity(x: Dict[str, Any]) -> Tuple[str, str, str]:
        return (
            _norm_code(x.get("sold_to_party")),
            _norm_code(x.get("ship_to_party")),
            _norm_text(x.get("ship_to_party_city") or x.get("CustomerCity")),
        )

    def _destination_filter(row: Dict[str, Any], candidates: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
        code_matches = [x for x in candidates if _commercial_exact(row, x)]
        plan_city = _norm_text(row.get("city"))
        commercial = list(code_matches)
        city_mismatch = False
        if plan_city:
            destination_matches = [
                x for x in code_matches
                if _norm_text(x.get("ship_to_party_city") or x.get("CustomerCity")) == plan_city
            ]
            if code_matches and not destination_matches:
                commercial = []
                city_mismatch = True
            elif destination_matches:
                commercial = destination_matches
        return commercial, code_matches, city_mismatch

    for original_index, row in indexed_rows:
        row_id = int(row.get("id") or 0)
        planned = max(0.0, _as_float(row.get("planned_weight")))
        so_no, so_item = _norm_so(row.get("so_no")), _norm_item(row.get("so_item"))
        # Start from the requested SO No for commercial validation/reference. For a standard
        # dated plan, SO_ITEM is traceability only and does not narrow the truck-completion pool.
        candidates_all = list(by_so.get(so_no, [])) if so_no else []
        warnings: List[str] = []
        fallback_used = False
        fallback_candidates_found = False
        fallback_pairs: List[Tuple[str, str]] = []
        fallback_note = ""
        explicit_batch_ids = {_clean(x) for x in (row.get("explicit_batch_ids") or []) if _clean(x)}
        missing_batch_ids: List[str] = []

        if explicit_batch_ids:
            # Batch Details is already a physical selection file. Match only the
            # explicitly listed batches inside the requested SO No; party codes and city
            # are not present in that export and are therefore read from the live row.
            commercial = [x for x in candidates_all if _batch_id(x) in explicit_batch_ids]
            code_matches = list(commercial)
            city_mismatch = False
            found_batch_ids = {_batch_id(x) for x in commercial}
            missing_batch_ids = sorted(explicit_batch_ids - found_batch_ids)
            if missing_batch_ids:
                sample = ", ".join(missing_batch_ids[:12])
                extra = f" and {len(missing_batch_ids) - 12} more" if len(missing_batch_ids) > 12 else ""
                warnings.append(f"Listed Batch Id(s) not found in the live yard feed: {sample}{extra}.")
            status = "PENDING" if commercial else "NOT_FOUND"
        elif candidates_all:
            commercial, code_matches, city_mismatch = _destination_filter(row, candidates_all)
            if not code_matches:
                status = "COMMERCIAL_MISMATCH"
            elif city_mismatch:
                status = "COMMERCIAL_MISMATCH"
                warnings.append("Destination city in the plan does not match the live Ship-to destination for these party codes.")
            else:
                status = "PENDING"
        else:
            # Requested SO No is absent from the live yard. A different SO is never
            # substituted, whatever its Sold-to / Ship-to / destination / dimensions.
            commercial, code_matches, city_mismatch = [], [], False
            status = "NOT_FOUND"
            warnings.append(
                f"Requested SO {so_no or '-'} was not found in the live yard. "
                "Material belonging to a different SO is never substituted."
            )

        for item in commercial:
            bid = _allocation_id(item) or f"ROW:{id(item)}"
            matched_unique[bid] = item
            if so_no:
                identity_by_so[so_no].add(_identity(item))

        # Names are validation/display fields only. A spelling variation never replaces
        # the exact party-code identity, but a disagreement is still surfaced.
        if commercial:
            live_sold_names = {_norm_text(x.get("sold_to_party_name")) for x in commercial if _norm_text(x.get("sold_to_party_name"))}
            live_ship_names = {_norm_text(x.get("ship_to_party_name")) for x in commercial if _norm_text(x.get("ship_to_party_name"))}
            if row.get("sold_to_name") and live_sold_names and _norm_text(row.get("sold_to_name")) not in live_sold_names:
                warnings.append("Sold-to name differs from live master data; party code match remains authoritative.")
            if row.get("ship_to_name") and live_ship_names and _norm_text(row.get("ship_to_name")) not in live_ship_names:
                warnings.append("Ship-to name differs from live master data; party code match remains authoritative.")

        # The uploaded dated Finishing plan authorizes dispatch demand, but live Google
        # Sheet FG remains mandatory. FI Status and Payment Status stay informational only.
        eligible: List[Dict[str, Any]] = []
        seen_eligible_allocations: set[str] = set()
        for x in commercial:
            if _is_used(x):
                continue
            allocation_id = _allocation_id(x)
            # Some live exports contain an identical physical-batch row more than
            # once. It is still one batch and must appear in only one Suggested DO.
            if allocation_id in seen_eligible_allocations:
                continue
            plan_probe = dict(x)
            plan_probe["plan_authorized"] = True
            plan_probe["plan_row_id"] = row_id or -1
            plan_probe["plan_source_row"] = int(row.get("source_row") or 0) or -1
            plan_probe["explicit_plan_batch"] = bool(explicit_batch_ids)
            plan_probe["plan_format"] = _clean(row.get("plan_format"))
            if dispatch_core._eligible(plan_probe):
                eligible.append(x)
                seen_eligible_allocations.add(allocation_id)
        blocked = [x for x in commercial if not _is_used(x) and x not in eligible]

        plan_type = _vehicle_type_from_plan(row.get("odc"))

        def _in_requested_item(x: Dict[str, Any]) -> bool:
            return _norm_item(x.get("SO_ITEM") or x.get("so_item")) == so_item

        def _live_class(x: Dict[str, Any]) -> str:
            return dispatch_core._batch_dimension_class(x.get("length"), x.get("width"))

        # SO No is the hard truck-completion boundary. SO_ITEM is retained only for SAP
        # traceability and may differ inside one Suggested DO. Explicit Batch Details remains
        # an explicit physical-selection file; the standard dated plan may use ANY LIVE-FG
        # batch of the same SO No (subject to the existing Sold-to / Ship-to / destination and
        # Normal/ODC protections) to complete the real 32 T / 40 T vehicle load.
        if explicit_batch_ids:
            selection_pool = list(eligible)
            authorization_ceiling = planned
            capacity_sequence: List[float] = []
        else:
            selection_pool = list(eligible)
            authorization_ceiling, capacity_sequence = _truck_authorization_ceiling_for_demand(planned)

        selected = choose_whole_batches_under_ceiling(selection_pool, authorization_ceiling)
        if not selected and selection_pool:
            # A physical batch is indivisible. Keep the existing safety fallback inside the
            # same SO No and only from live-FG material.
            selected = [min(selection_pool, key=lambda x: (dispatch_core._as_float(x.get("weight")), _batch_id(x)))]
            warnings.append(
                "The smallest live-FG whole batch of this SO exceeds the truck-completion ceiling and is included so the uploaded SO still receives a DO suggestion."
            )
        selected_weight = round(sum(dispatch_core._as_float(x.get("weight")) for x in selected), 3)
        if capacity_sequence and selected_weight > planned + 0.001:
            warnings.append(
                "Live FG of the same SO No (SO_ITEM may differ) was used above the uploaded row quantity only to complete the real "
                + "/".join(str(int(x)) for x in capacity_sequence)
                + " T truck-capacity plan within the approved whole-batch operating window."
            )

        type_scope = list(selected) or list(selection_pool)
        live_types = {_live_class(x) for x in type_scope}
        if type_scope and live_types and (plan_type not in live_types or len(live_types) > 1):
            warnings.append(
                f"Plan says {plan_type}; live dimensions show {', '.join(sorted(live_types))}. The safer ODC segregation is used where either source indicates ODC."
            )

        def _item_sort(v: str) -> Tuple[int, Any]:
            return (0, int(v)) if v.isdigit() else (1, v)

        selected_items_used = sorted(
            {_norm_item(x.get("SO_ITEM") or x.get("so_item")) for x in selected if _norm_item(x.get("SO_ITEM") or x.get("so_item"))},
            key=_item_sort,
        )
        same_so_items_present = sorted(
            {_norm_item(x.get("SO_ITEM") or x.get("so_item")) for x in candidates_all if _norm_item(x.get("SO_ITEM") or x.get("so_item"))},
            key=_item_sort,
        )

        for item in selected:
            copied = dict(item)
            copied["status"] = "FG"
            copied["plan_authorized"] = True
            copied["explicit_plan_batch"] = bool(explicit_batch_ids)
            copied["plan_format"] = _clean(row.get("plan_format"))
            copied["plan_row_id"] = row_id
            copied["plan_source_row"] = int(row.get("source_row") or 0)
            copied["plan_planned_weight"] = planned
            copied["plan_vehicle_type"] = plan_type
            copied["plan_row_ids"] = [row_id] if row_id else []
            copied["plan_source_rows"] = [int(row.get("source_row") or 0)]
            # The batch keeps its TRUE live SO_ITEM; the requested item is traced separately.
            batch_item = _norm_item(item.get("SO_ITEM") or item.get("so_item"))
            same_item = batch_item == so_item
            copied["plan_match_mode"] = "EXACT_SO_ITEM" if same_item else "SAME_SO_DIFFERENT_ITEM"
            copied["plan_requested_so_no"] = so_no
            copied["plan_requested_so_item"] = so_item
            copied["plan_fallback_note"] = "" if same_item else (
                f"Plan row requested SO {so_no} / Item {so_item or '-'}; this batch is Item {batch_item or '-'} of the same SO."
            )
            authorized_items.append(copied)
            used_allocations.add(_allocation_id(item))

        live_material_weight = round(sum(max(0.0, dispatch_core._as_float(x.get("weight"))) for x in commercial), 3)
        eligible_available = round(sum(max(0.0, dispatch_core._as_float(x.get("weight"))) for x in selection_pool), 3)
        blocked_weight = round(sum(max(0.0, dispatch_core._as_float(x.get("weight"))) for x in blocked), 3)

        ready_coverage = round(min(planned, eligible_available), 3)
        selection_gap = round(max(0.0, planned - selected_weight), 3)

        if status == "PENDING":
            if selected:
                status = "MATCHED"
            else:
                status = "NO_DISPATCHABLE_MATERIAL"

        result = dict(row)
        result.update({
            "match_status": status,
            "live_material_weight": live_material_weight,
            "eligible_fg_available_weight": eligible_available,
            "eligible_fg_coverage_weight": ready_coverage,
            "authorized_fg_weight": selected_weight,
            "batch_selection_gap_weight": selection_gap,
            "truck_capacity_sequence": [int(x) for x in capacity_sequence],
            "truck_authorization_ceiling_weight": round(float(authorization_ceiling or 0.0), 3),
            "relevant_wip_weight": 0.0,
            "wip_attention_weight": 0.0,
            "blocked_weight": blocked_weight,
            "shortfall_weight": 0.0,
            "unavailable_weight": 0.0,
            "selected_batch_count": len(selected),
            "selected_batches": [_batch_id(x) for x in selected if _batch_id(x)],
            "fallback_used": fallback_used,
            "fallback_candidates_found": fallback_candidates_found,
            "requested_so_no": so_no,
            "requested_so_item": so_item,
            "same_so_items_present": same_so_items_present,
            "selected_so_items": selected_items_used,
            "fallback_so_items": [{"so_no": a, "so_item": b} for a, b in fallback_pairs],
            "fallback_note": fallback_note,
            "warnings": warnings,
            "match_detail": {
                "so_item_candidates": sum(1 for x in candidates_all if _in_requested_item(x)),
                "same_so_candidates": len(candidates_all),
                "same_so_items_present": same_so_items_present,
                "selected_so_items": selected_items_used,
                "commercial_matches": len(commercial),
                "eligible_batches": len(selection_pool),
                "wip_batches": 0,
                "blocked_batches": len(blocked),
                "explicit_batches_requested": len(explicit_batch_ids),
                "explicit_batches_matched": len(explicit_batch_ids) - len(missing_batch_ids),
                "explicit_batches_missing": missing_batch_ids,
                "fallback_used": fallback_used,
                "fallback_candidates_found": fallback_candidates_found,
                "fallback_so_items": [{"so_no": a, "so_item": b} for a, b in fallback_pairs],
            },
        })
        row_results_by_index[original_index] = result

    # Complete same-SO candidate universe (REFERENCE ONLY - never dispatch demand).
    # Only the SO No and the commercial identity proven by that SO's plan rows are used;
    # SO_ITEM is ignored. Items are the flattened per-call copies, never the shared cache.
    same_so_available: Dict[str, List[Dict[str, Any]]] = {}
    for so_key, identities in identity_by_so.items():
        seen_pool: set[str] = set()
        pool: List[Dict[str, Any]] = []
        for x in by_so.get(so_key, []):
            if _batch_id(x) in reserved_batches or _identity(x) not in identities:
                continue
            allocation_id = _allocation_id(x)
            if allocation_id in seen_pool:
                continue
            probe = dict(x)
            probe["plan_authorized"] = True
            probe["plan_row_id"] = -1
            if not dispatch_core._eligible(probe):
                continue
            seen_pool.add(allocation_id)
            pool.append(x)
        if pool:
            same_so_available[so_key] = pool

    row_results = [row_results_by_index[i] for i in range(len(plan_rows)) if i in row_results_by_index]
    status_counts: Dict[str, int] = defaultdict(int)
    for row in row_results:
        status_counts[str(row.get("match_status") or "UNKNOWN")] += 1

    plan_weight = round(sum(_as_float(x.get("planned_weight")) for x in row_results), 3)
    eligible_fg_coverage = round(sum(_as_float(x.get("eligible_fg_coverage_weight")) for x in row_results), 3)
    authorized_fg = round(sum(_as_float(x.get("authorized_fg_weight")) for x in row_results), 3)
    matched_live = round(sum(dispatch_core._as_float(x.get("weight")) for x in matched_unique.values()), 3)

    return {
        "rows": row_results,
        "authorized_items": authorized_items,
        # Reference-only same-SO candidate universe keyed by normalised SO No.
        "same_so_available": same_so_available,
        "wip_opportunities": wip_opportunities,
        "summary": {
            "plan_weight": plan_weight,
            "matched_live_weight": matched_live,
            # Compatibility keys are retained for existing API consumers, but all
            # dated-plan selection uses live FG and all WIP/shortfall values remain zero in this workflow.
            "eligible_fg_weight": authorized_fg,
            "eligible_fg_coverage_weight": eligible_fg_coverage,
            "authorized_batch_weight": authorized_fg,
            "wip_attention_weight": 0.0,
            "plan_shortfall_weight": 0.0,
            "unavailable_not_found_weight": 0.0,
            "status_counts": dict(status_counts),
        },
    }

def build_user_selected_plan_pool(
    plan_rows: Sequence[Dict[str, Any]],
    assigned_bins: Dict[str, List[dict]],
    *,
    selected_so_numbers: Optional[Sequence[str]] = None,
    reserved_batch_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Return the uploaded-plan SO catalogue plus the live eligible material pool.

    This is the manual truck-builder path used after a dated plan is uploaded. The plan
    controls which SO numbers/commercial identities are available to the operator, while
    the live Google Sheet remains authoritative for physical batch, weight, bin and
    ``Status = FG``. SO_ITEM is traceability only. Multiple SO Nos explicitly selected by
    the operator may later share the same manually entered truck-weight target. Selected SOs
    may belong to different customers; the hard truck boundary is the same Ship-to / delivery destination.
    """
    selected = {_norm_so(x) for x in (selected_so_numbers or []) if _norm_so(x)}
    reserved = {_clean(x).upper() for x in (reserved_batch_ids or []) if _clean(x)}
    rows_by_so: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in plan_rows or []:
        so = _norm_so(row.get("so_no"))
        if so:
            rows_by_so[so].append(dict(row))

    all_items = dispatch_core._flatten_items(assigned_bins or {})
    eligible_by_so: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    reserved_by_so: Dict[str, int] = defaultdict(int)
    seen_by_so: Dict[str, set[str]] = defaultdict(set)

    def row_accepts_item(row: Dict[str, Any], item: Dict[str, Any]) -> bool:
        explicit_ids = {_clean(x).upper() for x in (row.get("explicit_batch_ids") or []) if _clean(x)}
        if explicit_ids:
            return _batch_id(item).upper() in explicit_ids
        sold = _norm_code(row.get("sold_to_code"))
        ship = _norm_code(row.get("ship_to_code"))
        if sold or ship:
            if not _commercial_exact(row, item):
                return False
            city = _norm_text(row.get("city"))
            if city and _norm_text(item.get("ship_to_party_city") or item.get("CustomerCity")) != city:
                return False
        return True

    for item in all_items:
        so = _norm_so(item.get("SO_No") or item.get("so_no"))
        if not so or so not in rows_by_so:
            continue
        if selected and so not in selected:
            continue
        matching_rows = [row for row in rows_by_so[so] if row_accepts_item(row, item)]
        if not matching_rows:
            continue
        # Active Created-DO reservations use the same composite identity as Quick
        # Dispatch.  A visible Batch value can repeat under another SO/SO_ITEM, so raw
        # Batch-text matching would incorrectly hide unrelated live FG material.
        if dispatch_core._quick_reserved(item, reserved):
            reserved_by_so[so] += 1
            continue
        if not dispatch_core._is_quick_so_eligible(item):
            continue
        allocation = _allocation_id(item)
        if allocation in seen_by_so[so]:
            continue
        seen_by_so[so].add(allocation)
        copied = dict(item)
        first = matching_rows[0]
        copied["plan_authorized"] = True
        copied["plan_row_id"] = int(first.get("id") or 0) or -1
        copied["plan_source_row"] = int(first.get("source_row") or 0) or -1
        copied["plan_row_ids"] = [int(r.get("id") or 0) for r in matching_rows if int(r.get("id") or 0)]
        copied["plan_source_rows"] = [int(r.get("source_row") or 0) for r in matching_rows if int(r.get("source_row") or 0)]
        copied["plan_vehicle_type"] = "ODC" if any(_vehicle_type_from_plan(r.get("odc")) == "ODC" for r in matching_rows) else "Normal"
        copied["plan_requested_so_no"] = so
        copied["plan_requested_so_item"] = ""
        copied["plan_match_mode"] = "USER_SELECTED_SO"
        eligible_by_so[so].append(copied)

    options: List[Dict[str, Any]] = []
    for so, plan_so_rows in rows_by_so.items():
        items = eligible_by_so.get(so, [])
        plan_weight = round(sum(max(0.0, _as_float(r.get("planned_weight"))) for r in plan_so_rows), 3)
        eligible_weight = round(sum(max(0.0, dispatch_core._as_float(x.get("weight"))) for x in items), 3)
        so_items = sorted(
            {_norm_item(r.get("so_item")) for r in plan_so_rows if _norm_item(r.get("so_item"))},
            key=lambda v: (0, int(v)) if v.isdigit() else (1, v),
        )
        live_items = sorted(
            {_norm_item(x.get("SO_ITEM") or x.get("so_item")) for x in items if _norm_item(x.get("SO_ITEM") or x.get("so_item"))},
            key=lambda v: (0, int(v)) if v.isdigit() else (1, v),
        )
        item_numbers = sorted(set(so_items) | set(live_items), key=lambda v: (0, int(v)) if v.isdigit() else (1, v))
        first_row = plan_so_rows[0] if plan_so_rows else {}
        customer = _clean(first_row.get("sold_to_name")) or (dispatch_core._display_customer_city(items)[0] if items else "")
        city = _clean(first_row.get("city")) or (dispatch_core._display_customer_city(items)[1] if items else "")
        if items:
            sold_name = dispatch_core._unique_join(items, "sold_to_party_name")
            ship_name = dispatch_core._unique_join(items, "ship_to_party_name")
        else:
            sold_name = _clean(first_row.get("sold_to_name"))
            ship_name = _clean(first_row.get("ship_to_name"))
        if eligible_weight > 0:
            reason = ""
        elif reserved_by_so.get(so, 0):
            reason = "No uncommitted live FG Plate/CTL Plate material"
        else:
            reason = "No live Status=FG Plate/CTL Plate material matching this plan SO"
        sold_to_party = (dispatch_core._unique_join(items, "sold_to_party") if items else "") or _clean(first_row.get("sold_to_code"))
        ship_to_party = (dispatch_core._unique_join(items, "ship_to_party") if items else "") or _clean(first_row.get("ship_to_code"))
        ship_to_city = city or (dispatch_core._unique_join(items, "ship_to_party_city", ", ") if items else "")
        customer_key = dispatch_core._norm_customer(sold_to_party or sold_name or customer)
        customer_label = sold_name or customer or sold_to_party
        options.append({
            "so_no": so,
            "customer_key": customer_key,
            "customer_label": customer_label,
            "customer": customer,
            "city": city,
            "sold_to_party_name": sold_name,
            "ship_to_party_name": ship_name,
            "sold_to_party": sold_to_party,
            "ship_to_party": ship_to_party,
            "ship_to_party_city": ship_to_city,
            "so_items": item_numbers,
            "so_items_text": ", ".join(item_numbers),
            "plan_weight_t": plan_weight,
            "eligible_weight_t": eligible_weight,
            "eligible_weight": eligible_weight,
            "eligible_batches": len(items),
            "batch_count": len(items),
            "eligible": bool(items and eligible_weight > 0),
            "reason": reason,
            "reserved_batches": int(reserved_by_so.get(so, 0)),
        })

    options.sort(key=lambda x: (0, int(_norm_so(x.get("so_no")))) if _norm_so(x.get("so_no")).isdigit() else (1, _norm_so(x.get("so_no"))))
    selected_items: List[Dict[str, Any]] = []
    selected_keys = selected if selected else set(rows_by_so)
    for so in selected_keys:
        selected_items.extend(eligible_by_so.get(so, []))
    selected_items.sort(key=dispatch_core._stack_order_key)
    return {
        "options": options,
        "eligible_items": selected_items,
        "plan_so_count": len(options),
        "eligible_so_count": sum(1 for x in options if x.get("eligible")),
        "eligible_weight_t": round(sum(dispatch_core._as_float(x.get("weight")) for x in selected_items), 3),
        "eligible_batches": len(selected_items),
    }


def attach_lot_plan_trace(lots: Sequence[Dict[str, Any]]) -> None:
    """Attach plan-row consumption and same-SO / different-SO_ITEM trace to each lot."""
    for lot in lots:
        consumption: Dict[int, float] = defaultdict(float)
        source_rows: Dict[int, int] = {}
        fallback_seen = set()
        fallback_mappings: List[Dict[str, Any]] = []
        for item in lot.get("items") or []:
            row_id = int(item.get("plan_row_id") or 0)
            if row_id:
                consumption[row_id] += max(0.0, _as_float(item.get("weight")))
                source_rows[row_id] = int(item.get("plan_source_row") or 0)
            if _clean(item.get("plan_match_mode")).upper() == "SAME_SO_DIFFERENT_ITEM":
                requested_so = _clean(item.get("plan_requested_so_no"))
                requested_item = _clean(item.get("plan_requested_so_item"))
                used_so = _clean(item.get("SO_No") or item.get("so_no"))
                used_item = _norm_item(item.get("SO_ITEM") or item.get("so_item"))
                key = (requested_so, requested_item, used_so, used_item)
                if key not in fallback_seen:
                    fallback_seen.add(key)
                    fallback_mappings.append({
                        "requested_so_no": requested_so,
                        "requested_so_item": requested_item,
                        "used_so_no": used_so,
                        "used_so_item": used_item,
                        "note": _clean(item.get("plan_fallback_note")),
                    })
        lot["plan_row_consumption"] = [
            {"plan_row_id": row_id, "source_row": source_rows.get(row_id), "weight": round(weight, 3)}
            for row_id, weight in sorted(consumption.items())
        ]
        lot["plan_fallback_mappings"] = fallback_mappings

def _payload_identity(item: Dict[str, Any]) -> Tuple[str, str, str, str, str]:
    """Identity usable for both raw yard items and lot payload items."""
    return (
        _batch_id(item),
        _norm_so(item.get("SO_No") or item.get("so_no")),
        _norm_item(item.get("SO_ITEM") or item.get("so_item")),
        dispatch_core._norm_bin(item.get("bin")),
        f"{dispatch_core._as_float(item.get('weight')):.3f}",
    )


def attach_same_so_available(lots: Sequence[Dict[str, Any]], same_so_available: Optional[Dict[str, List[Dict[str, Any]]]]) -> None:
    """Attach the complete same-SO candidate universe to each lot as REFERENCE data.

    ``lot["items"]`` (the selected DO batches) is never touched. The new fields are:
    same_so_available_items (each row flagged ``selected``), same_so_available_batch_count,
    same_so_available_weight and same_so_items_present. Weight, validation, target bin,
    movement, priority, loading point and do_key keep using ONLY ``lot["items"]``.
    """
    pools = same_so_available or {}
    for lot in lots:
        selected_items = list(lot.get("items") or [])
        so_keys = sorted({
            _norm_so(it.get("SO_No") or it.get("so_no"))
            for it in selected_items if _norm_so(it.get("SO_No") or it.get("so_no"))
        })
        idents = {
            (_norm_code(it.get("sold_to_party")), _norm_code(it.get("ship_to_party")))
            for it in selected_items
            if _norm_code(it.get("sold_to_party")) and _norm_code(it.get("ship_to_party"))
        }
        lot_class = (_clean(lot.get("dimension_class") or lot.get("vehicle_type")) or "Normal").upper()
        remaining = Counter(_payload_identity(it) for it in selected_items)

        chosen: List[Dict[str, Any]] = []
        for so_key in so_keys:
            for x in pools.get(so_key, []):
                ident = _payload_identity(x)
                if idents and (_norm_code(x.get("sold_to_party")), _norm_code(x.get("ship_to_party"))) not in idents:
                    continue
                x_class = dispatch_core._batch_dimension_class(x.get("length"), x.get("width")).upper()
                if x_class != lot_class and ident not in remaining:
                    continue  # Normal and ODC are never mixed in one reference list
                chosen.append(x)

        def _sort_key(x: Dict[str, Any]):
            so = _norm_so(x.get("SO_No") or x.get("so_no"))
            it = _norm_item(x.get("SO_ITEM") or x.get("so_item"))
            return (
                (0, int(so)) if so.isdigit() else (1, so),
                (0, int(it)) if it.isdigit() else (1, it),
                dispatch_core._norm_bin(x.get("bin")),
                _batch_id(x),
            )

        chosen.sort(key=_sort_key)
        payload_rows = dispatch_core._items_payload(chosen)
        marks = Counter(remaining)
        out_rows: List[Dict[str, Any]] = []
        for payload in payload_rows:
            ident = _payload_identity(payload)
            is_selected = marks[ident] > 0
            if is_selected:
                marks[ident] -= 1
            payload["selected"] = is_selected
            payload["selected_in_do"] = "YES" if is_selected else "NO"
            out_rows.append(payload)
        # Safety net: a selected batch must always appear in its own reference list.
        for it in selected_items:
            ident = _payload_identity(it)
            if marks[ident] > 0:
                marks[ident] -= 1
                extra = dict(it)
                extra["selected"] = True
                extra["selected_in_do"] = "YES"
                out_rows.append(extra)

        lot["same_so_available_items"] = out_rows
        lot["same_so_available_batch_count"] = len(out_rows)
        lot["same_so_available_weight"] = round(sum(max(0.0, _as_float(x.get("weight"))) for x in out_rows), 3)
        lot["same_so_items_present"] = sorted(
            {_norm_item(x.get("SO_ITEM") or x.get("so_item")) for x in out_rows if _norm_item(x.get("SO_ITEM") or x.get("so_item"))},
            key=lambda v: (0, int(v)) if v.isdigit() else (1, v),
        )


def compare_plan_rows(old_rows: Sequence[Dict[str, Any]], new_rows: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    def key(row: Dict[str, Any]) -> Tuple[str, str, str, str]:
        return _plan_row_key(row)

    old_map = {key(x): x for x in old_rows}
    new_map = {key(x): x for x in new_rows}
    added: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    quantity_changed: List[Dict[str, Any]] = []
    commercial_changed: List[Dict[str, Any]] = []

    for k, row in new_map.items():
        if k not in old_map:
            # Same SO/item with different commercial codes is called out separately.
            same_order = [x for ok, x in old_map.items() if ok[:2] == k[:2]]
            if same_order:
                commercial_changed.append({"so_no": row.get("so_no"), "so_item": row.get("so_item"), "old": same_order[0], "new": row})
            else:
                added.append(row)
            continue
        old = old_map[k]
        if abs(_as_float(old.get("planned_weight")) - _as_float(row.get("planned_weight"))) > 0.0005:
            quantity_changed.append({
                "so_no": row.get("so_no"), "so_item": row.get("so_item"),
                "old_weight": round(_as_float(old.get("planned_weight")), 3),
                "new_weight": round(_as_float(row.get("planned_weight")), 3),
            })
    for k, row in old_map.items():
        if k not in new_map and not any(nk[:2] == k[:2] for nk in new_map):
            removed.append(row)
    return {
        "added": added,
        "removed": removed,
        "quantity_changed": quantity_changed,
        "commercial_changed": commercial_changed,
    }


def safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)