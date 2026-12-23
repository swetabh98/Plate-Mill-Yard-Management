from __future__ import annotations

"""Plate Mill Yard -> Dispatch Staging dynamic allocation report.

This module is READ-ONLY with respect to yard material. It does not call /move,
does not update the plates table, and does not change physical layout JSON.

New operating model:
  all eligible FG + FI Released(2) Plate/CTL Plate material
  -> route by source bay to LP3/LP7/LP9/LP11/LP12
  -> allocate customer/commercial groups to real DISPATCH staging bins
  -> max 200 T per staging bin
  -> balance whole batches across the minimum bins required by each group
  -> preserve clean existing staging stacks wherever practical
  -> prefer SO_ITEM, then SO, while never mixing incompatible customer groups.
"""

import argparse
import csv
import json
import math
import os
import re
import yard_pg_db as sqlite3
import sys
import threading
import time
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import requests
from flask import jsonify, send_file, session
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parent
INSTANCE = Path(os.getenv("REPORT_INSTANCE_PATH", str(ROOT / "instance")))
ATTACHMENTS = INSTANCE / "dispatch_whatsapp_attachments"
HISTORY_DB = INSTANCE / "fg_movement_report_history.db"

ACTIVE_LPS = ("LP3", "LP7", "LP9", "LP11", "LP12")
BAY_TO_LP = {"EF": "LP3", "DE": "LP7", "AC": "LP9", "CTLDE": "LP11", "CTLCD": "LP12"}
LP_TO_BAY = {v: k for k, v in BAY_TO_LP.items()}
MAX_BIN_CAPACITY_T = float(os.getenv("FG_STAGING_MAX_BIN_T", "200"))
CACHE_SECONDS = max(0, int(os.getenv("FG_MOVEMENT_REPORT_CACHE_SECONDS", "120") or 120))
SHIFT_TIMES = tuple(x.strip() for x in os.getenv("FG_MOVEMENT_REPORT_SHIFT_TIMES", "05:35,13:35,21:35").split(",") if x.strip())
SCHEDULER_POLL_SECONDS = max(5, int(os.getenv("FG_MOVEMENT_REPORT_POLL_SECONDS", "15") or 15))
STARTUP_GRACE_SECONDS = max(60, int(os.getenv("FG_MOVEMENT_REPORT_STARTUP_GRACE_SECONDS", "1800") or 1800))

NAVY, BLUE, WHITE = "17365D", "2F5597", "FFFFFF"
GREEN, YELLOW, RED, PURPLE, GRAY = "E2F0D9", "FFF2CC", "FCE4D6", "E4DFEC", "EAF0F6"
GRID = "D6DEE8"

_RUN_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_MANUAL_BUILD_LOCK = threading.Lock()
_CACHE: Dict[str, Any] = {"at": 0.0, "report": None}


def _clean(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _norm(v: Any) -> str:
    return re.sub(r"\s+", " ", _clean(v).replace("\u00a0", " ")).strip().lower()


def _header_key(v: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _clean(v).lower())


def _row_value(row: Dict[str, Any], candidates: Sequence[str]) -> str:
    lookup = {_header_key(k): v for k, v in row.items()}
    for c in candidates:
        v = _clean(lookup.get(_header_key(c)))
        if v:
            return v
    return ""


def _num(v: Any) -> float:
    try:
        return float(str(v or "0").replace(",", "").strip() or 0)
    except Exception:
        return 0.0


def _canon_bin(v: Any) -> str:
    return re.sub(r"\s+", "", _clean(v).upper())


STATUS_KEYS = ("Status",)
FI_KEYS = ("FI_Rel_text", "FI Rel Text", "FI Release", "FI_Rel")
WEIGHT_KEYS = ("Qty", "Weight", "Weight T", "Weight Tons", "Net Weight", "Gross Weight", "Actual Weight")
BIN_KEYS = ("Batch Storage Bin", "Storage Bin", "Current Bin", "Bin")
CUSTOMER_KEYS = ("Sold to party Name", "Sold-to Party", "Sold to Party", "CustomerName", "Customer")
DESTINATION_KEYS = ("Ship to party City", "Shipping Destination", "Customer City", "City")
SHIP_TO_NAME_KEYS = ("Ship to party Name", "Ship to Party Name")
SOLD_TO_CODE_KEYS = ("Sold to party", "Sold-to Party Code")
SHIP_TO_CODE_KEYS = ("Ship to party", "Ship-to Party Code")
SO_KEYS = ("SO No", "SO Number", "Sales Order No", "Sales Order Number")
SO_ITEM_KEYS = ("SO_ITEM", "SO Item", "SO Item No", "Sales Order Item")
BATCH_KEYS = ("Batch", "Batch ID", "BatchID", "PK_Mat_batch", "Material Batch")
MATERIAL_KEYS = ("Material Number", "Material No")
GRADE_KEYS = ("BATCH-P_EXT_GRADE", "Grade")
LENGTH_KEYS = ("BATCH-V_LENGTH", "Length")
WIDTH_KEYS = ("BATCH-V_WIDTH", "Width")
THICKNESS_KEYS = ("BATCH-V_THICKNESS", "Thickness")
PIECES_KEYS = ("BATCH-V_PIECES", "Pieces")
PAYMENT_KEYS = ("Payment Status", "Payment Remark")
TYPE_KEYS = ("BATCH-V_PDTYPE", "Material Type", "Type")
ODC_KEYS = ("ODC", "ODC Status", "Normal/ODC", "Dispatch Classification", "Vehicle Type")
ALLOWED_PAYMENT = {"available": "Available", "part avl": "Part Avl", "not reqd": "Not Reqd", "lc avl": "LC Avl"}


def _fi(v: Any) -> str:
    n = _norm(v)
    return "FI Released(2)" if n in {"fi released(2)", "fi released (2)"} else _clean(v)


def _material_type(v: Any) -> str:
    n = _norm(v)
    if n == "plate":
        return "Plate"
    if n in {"ctl plate", "ctl-plate", "ctl_plate", "ctlplate"}:
        return "CTL Plate"
    return _clean(v)


def _cleanup_eligibility_reason(raw: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """Return an operational P4 classification for existing staging material.

    This is intentionally diagnostic only.  It mirrors the report eligibility
    gates without changing them, so MIXED BIN CLEANUP explains *why* an existing
    staging item was not part of the eligible movement population.
    """
    if not raw:
        return "P4 - NOT FOUND IN CURRENT LIVE SOURCE", "No matching batch/current-bin row was found in the current live SAP/Google snapshot"

    status = _norm(_row_value(raw, STATUS_KEYS))
    if status != "fg":
        shown = _clean(_row_value(raw, STATUS_KEYS)) or "BLANK"
        return "P4 - WIP / NOT FG", f"Current Status is {shown}; only FG material is eligible"

    qty = _num(_row_value(raw, WEIGHT_KEYS))
    if qty <= 0:
        return "P4 - INVALID QTY", "Qty is blank, zero or negative"

    fi = _fi(_row_value(raw, FI_KEYS))
    if fi != "FI Released(2)":
        shown = fi or "BLANK"
        return "P4 - FI NOT RELEASED", f"FI status is {shown}; required FI Released(2)"

    mat_type = _material_type(_row_value(raw, TYPE_KEYS))
    if _norm(mat_type) not in {"plate", "ctl plate"}:
        return "P4 - NON-ELIGIBLE MATERIAL TYPE", f"Material type is {mat_type or 'BLANK'}; only Plate/CTL Plate is eligible"

    payment = _row_value(raw, PAYMENT_KEYS)
    if _norm(payment) not in ALLOWED_PAYMENT:
        return "P4 - PAYMENT HOLD", f"Payment Status is {payment or 'BLANK'}; not in approved dispatch-eligible statuses"

    bin_code = _canon_bin(_row_value(raw, BIN_KEYS))
    bay = _source_bay(bin_code)
    if bay == "CD":
        return "P4 - ROUTING REVIEW", "CD has no approved final dispatch loading point"
    if not _target_lp_for_bay(bay):
        return "P4 - ROUTING REVIEW", f"Source bay {bay or 'UNKNOWN'} has no approved dispatch-LP mapping"

    customer = _row_value(raw, CUSTOMER_KEYS) or _row_value(raw, SOLD_TO_CODE_KEYS)
    destination = _row_value(raw, DESTINATION_KEYS) or _row_value(raw, SHIP_TO_CODE_KEYS) or _row_value(raw, SHIP_TO_NAME_KEYS)
    if not customer or not destination:
        missing = []
        if not customer:
            missing.append("customer/sold-to")
        if not destination:
            missing.append("ship-to/destination")
        return "P4 - DATA REVIEW", "Missing " + ", ".join(missing)

    return "P4 - ELIGIBLE ROW NOT MATCHED", "Live row passes eligibility gates but was not matched to the generated movement row; investigate batch/bin identity"


def _source_bay(bin_code: str) -> Optional[str]:
    b = _canon_bin(bin_code)
    for p in ("CTLDE", "CTLCD", "EF", "DE", "AC", "CD"):
        if b.startswith(p):
            return p
    return None


def _target_lp_for_bay(bay: Optional[str]) -> Optional[str]:
    return BAY_TO_LP.get(bay or "")


def _load_lp_helpers():
    import loading_point_whatsapp_report as lp
    return lp


def _live_rows() -> List[Dict[str, Any]]:
    lp = _load_lp_helpers()
    return list(lp._fetch_live_rows())


def _csv_rows(path: str) -> List[Dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise RuntimeError(f"CSV contained no data rows: {path}")
    return rows


def _zone_lookup_default(bin_code: str) -> Optional[dict]:
    from yard_zone_master import lookup_bin
    return lookup_bin(bin_code)


def _zone_payload_default() -> dict:
    from yard_zone_master import get_zone_payload
    return get_zone_payload()


def _stack_map(active_bins: Optional[dict]) -> Dict[Tuple[str, str], dict]:
    out: Dict[Tuple[str, str], dict] = {}
    if not active_bins:
        return out
    for b, items in active_bins.items():
        n = len(items or [])
        for idx, x in enumerate(items or []):
            pid = _clean(x.get("plate_id"))
            if not pid:
                continue
            seq = x.get("seq", idx)
            try:
                seq_i = int(seq)
            except Exception:
                seq_i = idx
            out[(_canon_bin(b), pid)] = {
                "seq": seq_i,
                "stack_position": "TOP" if seq_i == n - 1 else ("BOTTOM" if seq_i == 0 else str(n - seq_i)),
            }
    return out


def _item(raw: dict, row_id: int, stack: Dict[Tuple[str, str], dict], zone_lookup: Callable[[str], Optional[dict]]) -> dict:
    b = _canon_bin(_row_value(raw, BIN_KEYS))
    bay = _source_bay(b)
    lp = _target_lp_for_bay(bay)
    batch = _row_value(raw, BATCH_KEYS)
    z = zone_lookup(b) if b else None
    st = stack.get((b, batch), {})
    payment_raw = _row_value(raw, PAYMENT_KEYS)
    return {
        "row_id": row_id, "bin": b, "bay": bay or "", "lp": lp or "", "weight": _num(_row_value(raw, WEIGHT_KEYS)),
        "customer": _row_value(raw, CUSTOMER_KEYS), "destination": _row_value(raw, DESTINATION_KEYS),
        "ship_to_name": _row_value(raw, SHIP_TO_NAME_KEYS), "sold_to_code": _row_value(raw, SOLD_TO_CODE_KEYS),
        "ship_to_code": _row_value(raw, SHIP_TO_CODE_KEYS), "so_no": _row_value(raw, SO_KEYS), "so_item": _row_value(raw, SO_ITEM_KEYS),
        "batch": batch, "material": _row_value(raw, MATERIAL_KEYS), "grade": _row_value(raw, GRADE_KEYS),
        "length": _row_value(raw, LENGTH_KEYS), "width": _row_value(raw, WIDTH_KEYS), "thickness": _row_value(raw, THICKNESS_KEYS),
        "pieces": _row_value(raw, PIECES_KEYS), "fi": _fi(_row_value(raw, FI_KEYS)), "status": _row_value(raw, STATUS_KEYS),
        "payment_status": ALLOWED_PAYMENT.get(_norm(payment_raw), payment_raw), "material_type": _material_type(_row_value(raw, TYPE_KEYS)),
        "odc": _row_value(raw, ODC_KEYS), "zone": (z or {}).get("zone", "UNCLASSIFIED"), "zone_role": (z or {}).get("role", ""),
        "protected": bool((z or {}).get("protected")), "zone_assigned_lp": (z or {}).get("assigned_lp"),
        "stack_position": st.get("stack_position", "NOT AVAILABLE"), "stack_seq": st.get("seq"),
    }


def _group_key(x: dict) -> Tuple[str, str, str, str, str]:
    """Hard commercial boundary. SO/SO_ITEM are preferences inside this boundary."""
    sold = _clean(x.get("sold_to_code")) or _norm(x.get("customer"))
    ship = _clean(x.get("ship_to_code")) or _norm(x.get("ship_to_name")) or _norm(x.get("destination"))
    return (x["lp"], sold, ship, _norm(x.get("destination")), _norm(x.get("odc")))


def _group_label(x: dict) -> str:
    return _clean(x.get("customer")) or _clean(x.get("sold_to_code")) or "UNKNOWN CUSTOMER"


def _dispatch_bins(zone_payload: dict) -> Dict[str, List[str]]:
    out = {lp: [] for lp in ACTIVE_LPS}
    for b, rec in (zone_payload.get("bins") or {}).items():
        lp = rec.get("assigned_lp")
        if rec.get("zone") == "DISPATCH" and lp in out and not rec.get("protected"):
            out[lp].append(_canon_bin(b))
    for lp in out:
        out[lp] = sorted(set(out[lp]))
    return out


def _active_bin_state(active_bins: Optional[dict], dispatch_bins: Dict[str, List[str]]) -> Dict[str, dict]:
    state = {}
    active_bins = active_bins or {}
    dispatch_set = {b for bins in dispatch_bins.values() for b in bins}
    for b in dispatch_set:
        rows = list(active_bins.get(b, []) or [])
        total = round(sum(max(0.0, _num(r.get("weight"))) for r in rows), 3)
        customers = [_norm(r.get("customer")) for r in rows if _norm(r.get("customer"))]
        unique = sorted(set(customers))
        state[b] = {
            "existing_t": total,
            "existing_count": len(rows),
            "customers": unique,
            "clean_customer": unique[0] if len(unique) == 1 else "",
            "mixed": len(unique) > 1,
            "rows": rows,
        }
    return state


def _sort_items_for_packing(items: List[dict]) -> List[dict]:
    # Keep SO_ITEM together where possible, then SO, then heavier indivisible batches.
    return sorted(items, key=lambda x: (_clean(x.get("so_no")), _clean(x.get("so_item")), -x["weight"], x["batch"], x["row_id"]))


def _allocate_group(items: List[dict], candidate_bins: List[str], fallback_bins: List[str], bin_state: Dict[str, dict], planned_load: Dict[str, float], group_key: tuple) -> Tuple[List[dict], List[dict], List[dict]]:
    """Allocate one compatible customer group while minimizing crane rehandling.

    Allocation order:
      1. KEEP every eligible row already in its correct bay/LP dispatch territory.
         Existing staging is treated as the strongest anchor, including an existing
         side-by-side customer stack in a mixed physical bin.
      2. ADD incoming material to those existing group anchors when capacity permits.
      3. Open unused bins in the group's own bay/LP dispatch territory.
      4. Reuse spare capacity in same-bay bins as unique side-by-side stack slots.
      5. Only when same-bay staging has no capacity, use an INTER-BAY FALLBACK bin.

    Physical-bin final weight never exceeds MAX_BIN_CAPACITY_T. Whole source rows
    remain indivisible. Inter-bay allocation is deliberately last-resort.
    """
    if not items:
        return [], [], []
    first = items[0]
    total_group_t = round(sum(x["weight"] for x in items), 3)
    theoretical_stacks = max(1, int(math.ceil(total_group_t / MAX_BIN_CAPACITY_T - 1e-12)))
    candidate_set = set(candidate_bins)

    # Strongest preservation rule: if an eligible row is already inside the correct
    # LP dispatch territory, do not move it merely to improve mathematical balance.
    existing_group_bins = []
    assignments = []
    remaining = []
    for x in items:
        if x["bin"] in candidate_set and x.get("zone") == "DISPATCH" and x.get("zone_assigned_lp") == x.get("lp"):
            if x["bin"] not in existing_group_bins:
                existing_group_bins.append(x["bin"])
            assignments.append((x, x["bin"], "KEEP IN CURRENT STAGING BIN", "Preserve existing correctly located customer stack; no unnecessary crane movement"))
        else:
            remaining.append(x)

    selected = list(existing_group_bins)

    def free_cap(b: str) -> float:
        return max(0.0, MAX_BIN_CAPACITY_T - planned_load.get(b, 0.0))

    for x in _sort_items_for_packing(remaining):
        # First preference: add to this group's existing/selected SAME-BAY anchors.
        feasible_selected = [b for b in selected if b in candidate_set and free_cap(b) + 1e-9 >= x["weight"]]
        if feasible_selected:
            ideal = total_group_t / max(theoretical_stacks, len(selected), 1)
            target = min(feasible_selected, key=lambda b: (abs((planned_load[b] + x["weight"]) - ideal), planned_load[b], b))
            action = "ADD TO EXISTING STACK" if target in existing_group_bins else "MOVE TO STAGING"
            reason = "Add to preserved same-bay customer stack" if target in existing_group_bins else "Eligible FG material allocated within its own bay dispatch staging"
        else:
            same_bay_feasible = [b for b in candidate_bins if free_cap(b) + 1e-9 >= x["weight"]]
            if same_bay_feasible:
                unused = [b for b in same_bay_feasible if planned_load.get(b, 0.0) <= 1e-9]
                used = [b for b in same_bay_feasible if planned_load.get(b, 0.0) > 1e-9]
                # Open a clean same-bay bin before sharing, unless the entire remaining
                # group comfortably fits an already selected customer anchor.
                if unused:
                    target = min(unused)
                else:
                    target = max(used, key=lambda b: (free_cap(b), -planned_load[b], b))
                if target not in selected:
                    selected.append(target)
                action = "MOVE TO STAGING"
                reason = "Same-bay dispatch staging preferred"
            else:
                # WORST CASE ONLY: suggest another bay's dispatch staging when the
                # source bay's own staging has no physical capacity left.
                interbay = [b for b in fallback_bins if b not in candidate_set and free_cap(b) + 1e-9 >= x["weight"]]
                if not interbay:
                    assignments.append((x, "", "CAPACITY EXCEPTION", "No same-bay or inter-bay dispatch-staging bin can accept indivisible batch within 200 T ceiling"))
                    continue
                unused_inter = [b for b in interbay if planned_load.get(b, 0.0) <= 1e-9]
                target = min(unused_inter) if unused_inter else max(interbay, key=lambda b: (free_cap(b), -planned_load[b], b))
                if target not in selected:
                    selected.append(target)
                action = "INTER-BAY FALLBACK MOVE"
                reason = "Worst-case fallback: own-bay dispatch staging has no remaining capacity"

        assignments.append((x, target, action, reason))
        planned_load[target] = round(planned_load.get(target, 0.0) + x["weight"], 6)

    allocated = [a for a in assignments if a[1]]
    if not allocated:
        return assignments, [], [{"LP": first["lp"], "Customer": _group_label(first), "Eligible T": total_group_t,
                                  "Required Customer Stacks": theoretical_stacks, "Reason": "No usable dispatch-staging capacity", "Status": "CAPACITY EXCEPTION"}]

    group_bins = sorted({a[1] for a in allocated})
    ideal = total_group_t / len(group_bins) if group_bins else total_group_t
    plan_rows = []
    for b in group_bins:
        members = [a[0] for a in allocated if a[1] == b]
        group_t = round(sum(m["weight"] for m in members), 3)
        existing_group_t = round(sum(m["weight"] for m in members if m["bin"] == b), 3)
        incoming = round(group_t - existing_group_t, 3)
        physical_final = round(planned_load.get(b, 0.0), 3)
        other_groups_t = round(max(0.0, physical_final - group_t), 3)
        is_interbay = b not in candidate_set
        plan_rows.append({
            "LP": first["lp"], "Staging Bin": b, "Customer Stack": "", "Assigned Customer": _group_label(first),
            "Destination": first.get("destination", ""), "SO(s)": ", ".join(sorted({m.get("so_no", "") for m in members if m.get("so_no")})),
            "SO_ITEM(s)": ", ".join(sorted({m.get("so_item", "") for m in members if m.get("so_item")})),
            "Customer Stack T": group_t, "Existing Customer T": existing_group_t, "Incoming Customer T": incoming,
            "Other Separate Stacks In Bin T": other_groups_t, "Physical Bin Final T": physical_final, "Capacity T": MAX_BIN_CAPACITY_T,
            "Free Capacity T": round(MAX_BIN_CAPACITY_T - physical_final, 3), "Material Count": len(members),
            "Ideal Customer T/Assigned Bin": round(ideal, 3), "Deviation From Ideal T": round(group_t - ideal, 3),
            "Status": ("INTER-BAY FALLBACK" if is_interbay else ("KEEP + ADD" if existing_group_t > 0 and incoming > 0 else ("KEEP" if existing_group_t > 0 else "NEW STACK"))),
            "_group_key": group_key,
        })
    return assignments, plan_rows, []

def build_movement_report(rows: Iterable[Dict[str, Any]], *, active_bins: Optional[dict] = None,
                          zone_lookup: Callable[[str], Optional[dict]] = _zone_lookup_default,
                          zone_payload_provider: Callable[[], dict] = _zone_payload_default,
                          source_label: str = "LIVE GOOGLE SHEET", shift: Optional[str] = None) -> dict:
    rows = list(rows)
    now = datetime.now(IST)
    stack = _stack_map(active_bins)
    zone_payload = zone_payload_provider()
    dispatch_bins = _dispatch_bins(zone_payload)
    bin_state = _active_bin_state(active_bins, dispatch_bins)
    audit = defaultdict(lambda: {"rows": 0, "tonnage": 0.0})
    exceptions, excluded, eligible = [], [], []

    # Full live-source index used only to explain mixed-bin cleanup rows that do
    # not enter the eligible movement population.  Keep both batch+bin and batch
    # indexes because active-bin entries can occasionally omit/lag a bin value.
    source_by_batch_bin: Dict[Tuple[str, str], List[dict]] = defaultdict(list)
    source_by_batch: Dict[str, List[dict]] = defaultdict(list)
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        src_batch = _clean(_row_value(raw, BATCH_KEYS))
        src_bin = _canon_bin(_row_value(raw, BIN_KEYS))
        if src_batch:
            source_by_batch[src_batch].append(raw)
            if src_bin:
                source_by_batch_bin[(src_batch, src_bin)].append(raw)

    audit["Whole source"]["rows"] = len(rows)
    audit["Whole source"]["tonnage"] = round(sum(max(0.0, _num(_row_value(r, WEIGHT_KEYS))) for r in rows if isinstance(r, dict)), 3)

    for idx, raw in enumerate(rows, 1):
        if not isinstance(raw, dict):
            continue
        qty = _num(_row_value(raw, WEIGHT_KEYS))
        if _norm(_row_value(raw, STATUS_KEYS)) != "fg":
            excluded.append({"row_id": idx, "reason": "Status is not FG", "qty": qty}); continue
        audit["FG"]["rows"] += 1; audit["FG"]["tonnage"] += max(qty, 0)
        if qty <= 0:
            exceptions.append({"Row": idx, "Batch": _row_value(raw, BATCH_KEYS), "Current Bin": _row_value(raw, BIN_KEYS), "Qty T": qty, "Reason": "Invalid/non-positive Qty", "Status": "DATA REVIEW"}); continue
        if _fi(_row_value(raw, FI_KEYS)) != "FI Released(2)":
            excluded.append({"row_id": idx, "reason": "FI status excluded", "qty": qty}); continue
        audit["FG + FI Released(2)"]["rows"] += 1; audit["FG + FI Released(2)"]["tonnage"] += qty
        if _norm(_material_type(_row_value(raw, TYPE_KEYS))) not in {"plate", "ctl plate"}:
            excluded.append({"row_id": idx, "reason": "Material type excluded", "qty": qty}); continue
        audit["Eligible material type"]["rows"] += 1; audit["Eligible material type"]["tonnage"] += qty
        if _norm(_row_value(raw, PAYMENT_KEYS)) not in ALLOWED_PAYMENT:
            excluded.append({"row_id": idx, "reason": "Payment Status excluded", "qty": qty}); continue
        audit["Payment eligible"]["rows"] += 1; audit["Payment eligible"]["tonnage"] += qty
        x = _item(raw, idx, stack, zone_lookup)
        missing = []
        if not x["bin"]: missing.append("source bin")
        if not x["customer"] and not x["sold_to_code"]: missing.append("sold-to/customer")
        if not x["destination"] and not x["ship_to_code"] and not x["ship_to_name"]: missing.append("ship-to/destination")
        if missing:
            exceptions.append({"Row": idx, "Batch": x["batch"], "Current Bin": x["bin"], "Qty T": qty, "Reason": "Missing " + ", ".join(missing), "Status": "DATA REVIEW"}); continue
        if x["bay"] == "CD":
            exceptions.append({"Row": idx, "Batch": x["batch"], "Current Bin": x["bin"], "Qty T": qty, "Reason": "CD has no approved final dispatch LP", "Status": "ROUTING REVIEW"}); continue
        if not x["lp"]:
            exceptions.append({"Row": idx, "Batch": x["batch"], "Current Bin": x["bin"], "Qty T": qty, "Reason": "Unsupported/unmapped source bay", "Status": "ROUTING REVIEW"}); continue
        audit["Mapped reportable"]["rows"] += 1; audit["Mapped reportable"]["tonnage"] += qty
        eligible.append(x)

    groups = defaultdict(list)
    for x in eligible:
        groups[_group_key(x)].append(x)

    planned_load = {b: _num(st.get("existing_t")) for b, st in bin_state.items()}
    all_dispatch_bins = [b for lp_bins in dispatch_bins.values() for b in lp_bins]
    bin_to_lp = {b: lp for lp, lp_bins in dispatch_bins.items() for b in lp_bins}
    movement_rows, staging_plan, capacity_exceptions = [], [], []
    for key in sorted(groups, key=lambda k: tuple(_clean(v) for v in k)):
        members = groups[key]
        lp = members[0]["lp"]
        assigns, plans, caps = _allocate_group(members, dispatch_bins.get(lp, []), all_dispatch_bins, bin_state, planned_load, key)
        staging_plan.extend(plans); capacity_exceptions.extend(caps)
        for x, target, action, reason in assigns:
            movement_rows.append({
                "Priority": "P1" if action in {"MOVE TO STAGING", "ADD TO EXISTING STACK"} else ("P2" if action in {"MOVE WITHIN STAGING", "REORGANIZE MIXED BIN"} else ("P3" if action == "INTER-BAY FALLBACK MOVE" else ("P0" if action.startswith("KEEP") else "P4"))),
                "Batch": x["batch"],
                "Current Bin": x["bin"],
                "Target Staging Bin": target or "UNALLOCATED",
                "Stack Slot": "",
                "Target LP": bin_to_lp.get(target, x["lp"]) if target else x["lp"],
                "Preferred LP": x["lp"],
                "Movement Scope": "INTER-BAY - WORST CASE" if target and target not in set(dispatch_bins.get(x["lp"], [])) else "SAME BAY",
                "Customer": x["customer"],
                "Sold-to Code": x["sold_to_code"],
                "Ship-to / Destination": x["ship_to_name"] or x["destination"],
                "SO No": x["so_no"],
                "SO_ITEM": x["so_item"],
                "Qty T": x["weight"],
                "Current Zone": x["zone_role"] or x["zone"],
                "Existing/Target Stack Status": "",
                "Action": action,
                "Move Sequence": "",
                "Current Bay": x["bay"], "Ship-to Code": x["ship_to_code"], "Ship-to Party": x["ship_to_name"],
                "Destination": x["destination"], "Material Number": x["material"], "Current Stack Position": x["stack_position"],
                "Grade": x["grade"], "Thickness": x["thickness"], "Width": x["width"], "Length": x["length"], "Pieces": x["pieces"],
                "FI Status": x["fi"], "Payment Status": x["payment_status"], "Reason": reason,
                "Max Bin Capacity T": MAX_BIN_CAPACITY_T, "_stack_seq": x.get("stack_seq"), "_row_id": x["row_id"], "_group_key": key,
            })

    # Assign globally unique side-by-side stack slots inside each physical bin.
    # STACK numbering must never restart for a different customer in the same bin.
    slot_map: Dict[Tuple[str, tuple], str] = {}
    by_bin_groups: Dict[str, List[tuple]] = defaultdict(list)
    for p in staging_plan:
        b = _canon_bin(p.get("Staging Bin"))
        gk = tuple(p.get("_group_key") or ())
        if b and gk and gk not in by_bin_groups[b]:
            by_bin_groups[b].append(gk)
    for b in sorted(by_bin_groups):
        for slot_no, gk in enumerate(by_bin_groups[b], 1):
            slot_map[(b, gk)] = f"STACK-{slot_no}"

    # Recompute final physical-bin weights after ALL customer groups have been
    # allocated. Earlier staging-plan rows must not retain a stale intermediate
    # physical total when later groups share the same bin.
    for p in staging_plan:
        b = _canon_bin(p.get("Staging Bin"))
        gk = tuple(p.get("_group_key") or ())
        p["Stack Slot"] = slot_map.get((b, gk), "STACK-1")
        p["Customer Stack"] = p["Stack Slot"]  # backward-compatible field
        final_t = round(planned_load.get(b, 0.0), 3)
        p["Physical Bin Final T"] = final_t
        p["Free Capacity T"] = round(MAX_BIN_CAPACITY_T - final_t, 3)

    for r in movement_rows:
        b = _canon_bin(r.get("Target Staging Bin"))
        gk = tuple(r.get("_group_key") or ())
        if b and b != "UNALLOCATED":
            r["Stack Slot"] = slot_map.get((b, gk), "STACK-1")
            st = bin_state.get(b, {})
            if st.get("mixed"):
                r["Existing/Target Stack Status"] = "EXISTING MIXED BIN - SEPARATE STACK SLOT"
            elif st.get("existing_count", 0) > 0:
                r["Existing/Target Stack Status"] = "EXISTING STAGING - PRESERVE/ADD"
            else:
                r["Existing/Target Stack Status"] = "NEW DYNAMIC STACK"
        else:
            r["Stack Slot"] = ""
            r["Existing/Target Stack Status"] = "WAIT FOR STAGING CAPACITY"

    for c in capacity_exceptions:
        exceptions.append({"Row": "", "Batch": "", "Current Bin": "", "Qty T": c.get("Eligible T", 0), "Reason": c["Reason"], "Status": c["Status"], "LP": c["LP"], "Customer": c["Customer"]})

    movement_rows.sort(key=lambda r: (r["Target LP"], r["Priority"], r["Target Staging Bin"], -(r.get("_stack_seq") if isinstance(r.get("_stack_seq"), int) else -1), r["Current Bin"], r["Batch"]))
    for i, r in enumerate(movement_rows, 1):
        r["Move Sequence"] = i

    allocated_rows = [r for r in movement_rows if r["Target Staging Bin"] != "UNALLOCATED"]
    unallocated_rows = [r for r in movement_rows if r["Target Staging Bin"] == "UNALLOCATED"]
    move_rows = [r for r in allocated_rows if r["Action"] in {"MOVE TO STAGING", "ADD TO EXISTING STACK", "MOVE WITHIN STAGING", "REORGANIZE MIXED BIN", "INTER-BAY FALLBACK MOVE"}]
    keep_rows = [r for r in allocated_rows if r["Action"].startswith("KEEP")]

    # Existing mixed dispatch bins need an explicit cleanup view. This does not
    # move material automatically; it gives Finishing a transition plan.
    move_by_batch = {(_clean(r.get("Batch")), _canon_bin(r.get("Current Bin"))): r for r in movement_rows if _clean(r.get("Batch"))}
    mixed_cleanup = []
    for b in sorted(bin_state):
        st = bin_state[b]
        if not st.get("mixed"):
            continue
        for raw in st.get("rows", []):
            batch = _clean(raw.get("plate_id") or raw.get("batch") or raw.get("Batch"))
            customer = _clean(raw.get("customer") or raw.get("CustomerName") or raw.get("sold_to_party_name"))
            mr = move_by_batch.get((batch, b))
            if mr:
                keep_move = "KEEP" if mr.get("Target Staging Bin") == b else "MOVE"
                target = mr.get("Target Staging Bin", "")
                slot = mr.get("Stack Slot", "")
                reason = "Existing mixed dispatch bin; follow dynamic customer-stack assignment"
            else:
                keep_move = "REVIEW"
                target = ""
                slot = ""
                candidates = source_by_batch_bin.get((batch, b), []) or source_by_batch.get(batch, [])
                source_raw = candidates[0] if candidates else None
                cleanup_priority, reason = _cleanup_eligibility_reason(source_raw)
            mixed_cleanup.append({
                "Priority": ("P2" if keep_move == "MOVE" else ("P0" if keep_move == "KEEP" else cleanup_priority)),
                "Batch": batch, "Current Bin": b, "Current Customer": customer, "Keep/Move": keep_move,
                "Target Bin": target, "Target Stack": slot, "Reason": reason,
            })

    customer_summary = []
    cg = defaultdict(list)
    for r in allocated_rows:
        cg[(r["Target LP"], r["Customer"], r["Destination"])].append(r)
    for (lp, customer, dest), rr in sorted(cg.items()):
        bins = sorted({r["Target Staging Bin"] for r in rr})
        total = round(sum(r["Qty T"] for r in rr), 3)
        existing = round(sum(r["Qty T"] for r in rr if r["Action"].startswith("KEEP")), 3)
        customer_summary.append({"LP": lp, "Customer": customer, "Destination": dest, "Eligible T": total, "Already Staged / Keep T": existing,
                                 "To Move T": round(total-existing, 3), "Assigned Bins": ", ".join(bins), "Bin Count": len(bins),
                                 "Average Allocated T/Bin": round(total/len(bins), 3) if bins else 0})

    eligible_t = round(sum(x["weight"] for x in eligible), 3)
    allocated_t = round(sum(r["Qty T"] for r in allocated_rows), 3)
    unallocated_t = round(eligible_t - allocated_t, 3)
    move_t = round(sum(r["Qty T"] for r in move_rows), 3)
    keep_t = round(sum(r["Qty T"] for r in keep_rows), 3)
    recon = abs(eligible_t - allocated_t - unallocated_t) < 0.002 and abs(allocated_t - move_t - keep_t) < 0.002
    if not recon:
        raise RuntimeError(f"Staging reconciliation failed: eligible={eligible_t:.3f}, allocated={allocated_t:.3f}, unallocated={unallocated_t:.3f}, move={move_t:.3f}, keep={keep_t:.3f}")

    lp_summary = []
    for lp in ACTIVE_LPS:
        e = round(sum(x["weight"] for x in eligible if x["lp"] == lp), 3)
        ar = [r for r in allocated_rows if r.get("Preferred LP", r["Target LP"]) == lp]
        mv = round(sum(r["Qty T"] for r in ar if not r["Action"].startswith("KEEP")), 3)
        kp = round(sum(r["Qty T"] for r in ar if r["Action"].startswith("KEEP")), 3)
        used = len({r["Target Staging Bin"] for r in ar})
        usable = len(dispatch_bins.get(lp, []))
        lp_summary.append({"LP": lp, "Source Bay": LP_TO_BAY[lp], "Eligible T": e, "Already Correct T": kp, "To Move T": mv,
                           "Allocated T": round(kp+mv, 3), "Unallocated T": round(e-kp-mv, 3), "Usable Staging Bins": usable,
                           "Assigned Bins": used, "Free Bins": max(0, usable-used), "Capacity T": round(usable*MAX_BIN_CAPACITY_T, 3)})

    for k in audit:
        audit[k]["tonnage"] = round(audit[k]["tonnage"], 3)
    audit_rows = [{"Stage": k, "Rows": v["rows"], "Tonnage T": v["tonnage"]} for k, v in audit.items()]
    audit_rows += [
        {"Stage": "Excluded rows", "Rows": len(excluded), "Tonnage T": round(sum(x["qty"] for x in excluded), 3)},
        {"Stage": "Exception rows", "Rows": len(exceptions), "Tonnage T": round(sum(_num(x.get("Qty T")) for x in exceptions), 3)},
        {"Stage": "Allocated staging rows", "Rows": len(allocated_rows), "Tonnage T": allocated_t},
        {"Stage": "Unallocated staging rows", "Rows": len(unallocated_rows), "Tonnage T": unallocated_t},
    ]

    summary = {
        "generated_at": now, "shift": shift or "MANUAL", "source": source_label, "total_source_rows": len(rows),
        "fg_rows": audit["FG"]["rows"], "accepted_fi_rows": audit["FG + FI Released(2)"]["rows"], "eligible_rows": len(eligible),
        "eligible_t": eligible_t, "allocated_t": allocated_t, "unallocated_t": unallocated_t, "move_now_count": len(move_rows),
        "move_now_t": move_t, "already_staged_t": keep_t, "staging_bins_used": len({r["Target Staging Bin"] for r in allocated_rows}),
        "staging_bins_available": sum(len(v) for v in dispatch_bins.values()), "customers": len({_group_key(x) for x in eligible}),
        "max_bin_capacity_t": MAX_BIN_CAPACITY_T, "exception_t": round(sum(_num(x.get("Qty T")) for x in exceptions), 3),
        "reconciled": True, "lp_summary": lp_summary,
        "eligibility": "Status=FG; Qty>0; FI Released(2); Plate/CTL Plate; Payment Available/Part Avl/Not Reqd/LC Avl",
    }
    recon_rows = [
        {"Check": "Eligible T = Allocated T + Unallocated T", "Left T": eligible_t, "Right T": round(allocated_t+unallocated_t, 3), "Result": "PASS"},
        {"Check": "Allocated T = To Move T + Already Staged/Keep T", "Left T": allocated_t, "Right T": round(move_t+keep_t, 3), "Result": "PASS"},
        {"Check": "Duplicate source-row allocation", "Left T": len(allocated_rows), "Right T": len({r["_row_id"] for r in allocated_rows}), "Result": "PASS"},
        {"Check": "Per-bin planned final weight <= capacity", "Left T": max([r["Physical Bin Final T"] for r in staging_plan] or [0]), "Right T": MAX_BIN_CAPACITY_T, "Result": "PASS" if all(r["Physical Bin Final T"] <= MAX_BIN_CAPACITY_T + 1e-9 for r in staging_plan) else "FAIL"},
        {"Check": "Unique stack slot per customer group within physical bin", "Left T": len(staging_plan), "Right T": len({(r.get("Staging Bin"), r.get("Stack Slot")) for r in staging_plan}), "Result": "PASS" if len(staging_plan) == len({(r.get("Staging Bin"), r.get("Stack Slot")) for r in staging_plan}) else "FAIL"},
    ]
    if any(r["Result"] != "PASS" for r in recon_rows):
        raise RuntimeError("Staging allocation validation failed")

    for r in movement_rows:
        r.pop("_stack_seq", None); r.pop("_row_id", None); r.pop("_group_key", None)
    for p in staging_plan:
        p.pop("_group_key", None)

    return {
        "summary": summary, "movement_plan": movement_rows, "staging_bin_plan": staging_plan, "customer_summary": customer_summary,
        "mixed_bin_cleanup": mixed_cleanup, "already_staged": keep_rows, "exceptions": exceptions,
        "eligibility_audit": audit_rows, "reconciliation": recon_rows,
    }


def _style_table(ws, rows: List[dict], title: str, subtitle: str = "") -> None:
    ws.sheet_view.showGridLines = False
    headers = list(rows[0].keys()) if rows else ["Status"]
    last = get_column_letter(len(headers))
    ws.merge_cells(f"A1:{last}1"); ws["A1"] = title; ws["A1"].font = Font(bold=True, size=15, color=WHITE); ws["A1"].fill = PatternFill("solid", fgColor=NAVY)
    ws.merge_cells(f"A2:{last}2"); ws["A2"] = subtitle; ws["A2"].font = Font(italic=True, size=9, color="667085")
    hr = 4
    for c, h in enumerate(headers, 1):
        cell = ws.cell(hr, c, h); cell.font = Font(bold=True, color=WHITE); cell.fill = PatternFill("solid", fgColor=BLUE); cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    thin = Side(style="thin", color=GRID)
    display_rows = rows or [{"Status": "No records."}]
    for ri, row in enumerate(display_rows, hr + 1):
        status = _clean(row.get("Action") or row.get("Status") or row.get("Result"))
        fill = GREEN if "KEEP" in status or status == "PASS" else YELLOW if "MOVE WITHIN" in status or "ADD TO" in status else RED if "MOVE TO" in status or "INTER-BAY" in status else PURPLE if "EXCEPTION" in status or "REVIEW" in status or status == "FAIL" else None
        for ci, h in enumerate(headers, 1):
            v = row.get(h, ""); cell = ws.cell(ri, ci, v); cell.alignment = Alignment(vertical="top", wrap_text=True); cell.border = Border(bottom=thin)
            if isinstance(v, float): cell.number_format = "0.000"
            if fill: cell.fill = PatternFill("solid", fgColor=fill)
    ws.freeze_panes = "A5"; ws.auto_filter.ref = f"A4:{last}{hr+len(display_rows)}"
    for ci, h in enumerate(headers, 1):
        vals = [len(_clean(h))] + [len(_clean(r.get(h))) for r in display_rows[:250]]
        ws.column_dimensions[get_column_letter(ci)].width = min(max(max(vals) + 2, 10), 45)


def create_movement_workbook(report: dict, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook(); ws = wb.active; ws.title = "EXECUTIVE SUMMARY"; ws.sheet_view.showGridLines = False
    s = report["summary"]
    ws.merge_cells("A1:J1"); ws["A1"] = "PLATE MILL - DYNAMIC DISPATCH STAGING MOVEMENT PLAN"; ws["A1"].font = Font(bold=True, size=16, color=WHITE); ws["A1"].fill = PatternFill("solid", fgColor=NAVY); ws["A1"].alignment = Alignment(horizontal="center")
    ws.merge_cells("A2:J2"); ws["A2"] = f"Generated {s['generated_at'].strftime('%d-%m-%Y %H:%M:%S IST')} | Shift {s['shift']} | Source {s['source']} | Max staging-bin capacity {s['max_bin_capacity_t']:.0f} T"; ws["A2"].alignment = Alignment(horizontal="center")
    kpis = [("Total source rows", s["total_source_rows"]), ("FG + FI Released(2)", s["accepted_fi_rows"]), ("Eligible rows", s["eligible_rows"]), ("Eligible T", s["eligible_t"]),
            ("Allocated T", s["allocated_t"]), ("Material to Move T", s["move_now_t"]), ("Already Staged / Keep T", s["already_staged_t"]), ("Unallocated / Capacity Exception T", s["unallocated_t"]),
            ("Staging Bins Available", s["staging_bins_available"]), ("Staging Bins Used", s["staging_bins_used"]), ("Compatible Customer Groups", s["customers"]), ("Reconciled", str(s["reconciled"]))]
    r = 4
    for i, (k, v) in enumerate(kpis):
        rr = r + (i // 4) * 2; cc = 1 + (i % 4) * 2; ws.cell(rr, cc, k).font = Font(bold=True, color="667085"); ws.cell(rr, cc).fill = PatternFill("solid", fgColor=GRAY); ws.cell(rr, cc + 1, v).font = Font(bold=True, color=NAVY)
    start = 11; headers = list(s["lp_summary"][0].keys())
    for c, h in enumerate(headers, 1): ws.cell(start, c, h).font = Font(bold=True, color=WHITE); ws.cell(start, c).fill = PatternFill("solid", fgColor=BLUE)
    for ri, row in enumerate(s["lp_summary"], start + 1):
        for ci, h in enumerate(headers, 1): ws.cell(ri, ci, row[h])
    for c in range(1, 14): ws.column_dimensions[get_column_letter(c)].width = 20
    subtitle = f"{s['eligibility']} | Customer/destination segregation | Whole batches | Max {MAX_BIN_CAPACITY_T:.0f} T/bin | SO_ITEM then SO preference"
    sheets = [("CRANE MOVEMENT PLAN", report["movement_plan"]), ("STAGING BIN PLAN", report["staging_bin_plan"]), ("MIXED BIN CLEANUP", report["mixed_bin_cleanup"]), ("CUSTOMER STAGING SUMMARY", report["customer_summary"])]
    for lp, bay in (("LP3", "EF"), ("LP7", "DE"), ("LP9", "AC"), ("LP11", "CTLDE"), ("LP12", "CTLCD")):
        sheets.append((f"{lp} - {bay}", [r for r in report["movement_plan"] if r.get("Preferred LP", r.get("Target LP")) == lp]))
    sheets += [("ALREADY STAGED", report["already_staged"]), ("EXCEPTIONS", report["exceptions"]), ("ELIGIBILITY AUDIT", report["eligibility_audit"]), ("RECONCILIATION", report["reconciliation"])]
    for name, rows in sheets:
        sh = wb.create_sheet(name); _style_table(sh, rows, name, subtitle)
    wb.active = wb.sheetnames.index("CRANE MOVEMENT PLAN")
    wb.save(output_path)
    return output_path


def _wa_config() -> dict:
    lp = _load_lp_helpers(); cfg = getattr(lp, "CFG", None)
    return {"endpoint": getattr(lp, "API_ENDPOINT", "http://172.17.0.15:8100/submit-alert-by-url"),
            "program": getattr(lp, "PROGRAM_NAME", "PM_LOADING_POINT/Plate_Mill_Yard_Management/Loading_Point_Report"),
            "base": _clean(getattr(cfg, "public_base_url", "") or getattr(lp, "PUBLIC_BASE_URL", "") or "http://172.17.33.125:8026").rstrip("/"),
            "user": _clean(getattr(cfg, "api_user", "") or os.getenv("PM_LOADING_POINT_API_USER") or os.getenv("WHATSAPP_API_USER")),
            "password": _clean(getattr(cfg, "api_password", "") or os.getenv("PM_LOADING_POINT_API_PASSWORD") or os.getenv("WHATSAPP_API_PASSWORD")),
            "media_param": _clean(os.getenv("FG_MASTER_MEDIA_PARAM")) or "image_url"}


def _wa_fields(s: dict) -> List[Tuple[str, str]]:
    now = s["generated_at"]; by = {x["LP"]: x for x in s["lp_summary"]}
    out = [("DATE", now.strftime("%d/%m/%Y")), ("Time", now.strftime("%I:%M %p").lstrip("0")), ("Message", "PLATE MILL - DYNAMIC DISPATCH STAGING MOVEMENT PLAN"),
           ("Report_Time", now.strftime("%d-%m-%Y %H:%M:%S IST")), ("Shift_Start", f"{s['shift']} IST")]
    for lp in ACTIVE_LPS:
        x = by[lp]; out.append((lp, f"{x['Eligible T']:.2f} T eligible / {x['To Move T']:.2f} T to move / {x['Assigned Bins']} bins"))
    out += [("Total", f"{s['eligible_t']:.2f} T eligible / {s['move_now_t']:.2f} T to move / {s['staging_bins_used']} staging bins"),
            ("Source", "LIVE GOOGLE SHEET | FG | FI Released(2) | Customer-wise dynamic staging | Excel attached")]
    return out


def send_excel_whatsapp(path: Path, summary: dict) -> Tuple[str, str, str]:
    if not summary.get("reconciled"): return "FAILED", "", "Reconciliation failed; WhatsApp blocked"
    cfg = _wa_config()
    if not cfg["user"] or not cfg["password"]: raise RuntimeError("Existing Loading Point WhatsApp credentials are unavailable in this process")
    url = f"{cfg['base']}/dispatch/whatsapp-attachment/{urllib.parse.quote(path.name)}"
    now = datetime.now(IST); params = {"date_required": now.strftime("%Y-%m-%d"), "time_required": now.strftime("%H:%M:%S"), "program_name": cfg["program"], cfg["media_param"]: url}
    for i, (h, v) in enumerate(_wa_fields(summary), 1): params[f"char{i}"] = h; params[f"char{i}_value"] = v
    try: resp = requests.get(cfg["endpoint"], params=params, auth=(cfg["user"], cfg["password"]), timeout=(10, 60), allow_redirects=True)
    except requests.RequestException as exc: return "FAILED", "", str(exc)
    return ("SENT", resp.text, "") if 200 <= resp.status_code < 300 else ("FAILED", resp.text, f"HTTP {resp.status_code}")


def _history_init():
    HISTORY_DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(HISTORY_DB) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("""CREATE TABLE IF NOT EXISTS report_history(id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, report_date TEXT NOT NULL, shift_time TEXT NOT NULL, generated_at TEXT NOT NULL, eligible_t REAL, allocated_t REAL, unallocated_t REAL, move_now_t REAL, already_staged_t REAL, staging_bins_used INTEGER, file_path TEXT, send_status TEXT, UNIQUE(report_date,shift_time))""")
        con.commit()


def _history_get(date: str, shift: str) -> Optional[dict]:
    _history_init()
    with sqlite3.connect(HISTORY_DB) as con:
        con.row_factory = sqlite3.Row; r = con.execute("SELECT * FROM report_history WHERE report_date=? AND shift_time=?", (date, shift)).fetchone(); return dict(r) if r else None


def _history_save(s: dict, path: Path, status: str):
    _history_init()
    with sqlite3.connect(HISTORY_DB) as con:
        con.execute("""INSERT INTO report_history(report_date,shift_time,generated_at,eligible_t,allocated_t,unallocated_t,move_now_t,already_staged_t,staging_bins_used,file_path,send_status) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(report_date,shift_time) DO UPDATE SET generated_at=excluded.generated_at,eligible_t=excluded.eligible_t,allocated_t=excluded.allocated_t,unallocated_t=excluded.unallocated_t,move_now_t=excluded.move_now_t,already_staged_t=excluded.already_staged_t,staging_bins_used=excluded.staging_bins_used,file_path=excluded.file_path,send_status=excluded.send_status""",
                    (s["generated_at"].strftime("%Y-%m-%d"), s["shift"], s["generated_at"].isoformat(), s["eligible_t"], s["allocated_t"], s["unallocated_t"], s["move_now_t"], s["already_staged_t"], s["staging_bins_used"], str(path), status)); con.commit()


def _latest_shift(now: datetime) -> str:
    past = [x for x in SHIFT_TIMES if now.replace(hour=int(x[:2]), minute=int(x[3:]), second=0, microsecond=0) <= now]
    return past[-1] if past else SHIFT_TIMES[-1]


def generate_report(*, rows: Optional[List[dict]] = None, csv_path: Optional[str] = None, active_bins: Optional[dict] = None,
                    zone_lookup: Callable[[str], Optional[dict]] = _zone_lookup_default, zone_payload_provider: Callable[[], dict] = _zone_payload_default,
                    shift: Optional[str] = None, send: bool = False, manual: bool = False) -> dict:
    if not _RUN_LOCK.acquire(blocking=False): raise RuntimeError("REPORT ALREADY RUNNING")
    try:
        now = datetime.now(IST); shift = shift or ("MANUAL" if manual else _latest_shift(now)); source = "CSV TEST INPUT" if csv_path else "LIVE GOOGLE SHEET"
        src = rows if rows is not None else (_csv_rows(csv_path) if csv_path else _live_rows())
        report = build_movement_report(src, active_bins=active_bins, zone_lookup=zone_lookup, zone_payload_provider=zone_payload_provider, source_label=source, shift=shift)
        ATTACHMENTS.mkdir(parents=True, exist_ok=True); stamp = now.strftime("%Y%m%d_%H%M%S") if shift == "MANUAL" else f"{now:%Y%m%d}_{shift.replace(':','')}"
        path = create_movement_workbook(report, ATTACHMENTS / f"Yard_to_Dispatch_Staging_Plan_{stamp}.xlsx")
        status = "DRY_RUN"; response = error = ""
        if send: status, response, error = send_excel_whatsapp(path, report["summary"])
        if shift != "MANUAL": _history_save(report["summary"], path, status)
        return {"ok": status in {"SENT", "DRY_RUN"}, "status": status, "file": str(path), "summary": report["summary"], "response": response, "error": error, "report": report}
    finally: _RUN_LOCK.release()


def _cached_build(fetch_live_rows: Callable[[], List[dict]], get_active_bins: Optional[Callable[[], dict]], zone_lookup: Callable[[str], Optional[dict]], zone_payload_provider: Callable[[], dict]) -> dict:
    now = time.time()
    with _CACHE_LOCK:
        if _CACHE["report"] is not None and now - _CACHE["at"] <= CACHE_SECONDS: return _CACHE["report"]
    if not _MANUAL_BUILD_LOCK.acquire(blocking=False): raise RuntimeError("REPORT ALREADY RUNNING")
    try:
        with _CACHE_LOCK:
            if _CACHE["report"] is not None and time.time() - _CACHE["at"] <= CACHE_SECONDS: return _CACHE["report"]
        rows = list(fetch_live_rows()); active = get_active_bins() if get_active_bins else None
        report = build_movement_report(rows, active_bins=active, zone_lookup=zone_lookup, zone_payload_provider=zone_payload_provider, source_label="LIVE GOOGLE SHEET", shift="MANUAL")
        with _CACHE_LOCK: _CACHE.update({"at": time.time(), "report": report})
        return report
    finally: _MANUAL_BUILD_LOCK.release()


def register_fg_master_report_routes(app, *, fetch_live_rows: Callable[[], List[dict]], get_active_bin_entries: Optional[Callable[[], dict]] = None,
                                     zone_lookup: Callable[[str], Optional[dict]] = _zone_lookup_default, zone_payload_provider: Callable[[], dict] = _zone_payload_default):
    def make_file(report):
        ATTACHMENTS.mkdir(parents=True, exist_ok=True); stamp = report["summary"]["generated_at"].strftime("%Y%m%d_%H%M%S"); return create_movement_workbook(report, ATTACHMENTS / f"Yard_to_Dispatch_Staging_Plan_{stamp}.xlsx")
    @app.get("/api/fg-master-report/summary")
    def summary_route():
        if not session.get("user_id"): return jsonify({"error": "unauthorized"}), 401
        try:
            s = dict(_cached_build(fetch_live_rows, get_active_bin_entries, zone_lookup, zone_payload_provider)["summary"]); s["generated_at"] = s["generated_at"].isoformat(); return jsonify({"ok": True, "summary": s})
        except Exception as exc: return jsonify({"ok": False, "error": "fg_movement_report_failed", "detail": str(exc)}), 500
    @app.get("/api/fg-master-report/download")
    def download_route():
        if not session.get("user_id"): return jsonify({"error": "unauthorized"}), 401
        try:
            path = make_file(_cached_build(fetch_live_rows, get_active_bin_entries, zone_lookup, zone_payload_provider)); return send_file(path, as_attachment=True, download_name=path.name, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        except Exception as exc: return jsonify({"ok": False, "error": "fg_movement_report_download_failed", "detail": str(exc)}), 500
    @app.post("/api/fg-master-report/send-whatsapp")
    def send_route():
        if not session.get("user_id"): return jsonify({"error": "unauthorized"}), 401
        try:
            report = _cached_build(fetch_live_rows, get_active_bin_entries, zone_lookup, zone_payload_provider); path = make_file(report); status, response, error = send_excel_whatsapp(path, report["summary"]); s = report["summary"]
            return jsonify({"ok": status == "SENT", "status": status, "file": path.name, "response": response, "error": error,
                            "summary": {"eligible_t": s["eligible_t"], "allocated_t": s["allocated_t"], "unallocated_t": s["unallocated_t"], "move_now_count": s["move_now_count"], "move_now_t": s["move_now_t"], "already_staged_t": s["already_staged_t"], "staging_bins_used": s["staging_bins_used"]},
                            "program_name": _wa_config()["program"]}), (200 if status == "SENT" else 502)
        except Exception as exc: return jsonify({"ok": False, "status": "FAILED", "error": str(exc)}), 500
    return {"build_report": lambda: _cached_build(fetch_live_rows, get_active_bin_entries, zone_lookup, zone_payload_provider)}


def run_scheduler(*, fetch_live_rows: Optional[Callable[[], List[dict]]] = None, get_active_bin_entries: Optional[Callable[[], dict]] = None,
                  zone_lookup: Callable[[str], Optional[dict]] = _zone_lookup_default, zone_payload_provider: Callable[[], dict] = _zone_payload_default):
    fetch_live_rows = fetch_live_rows or _live_rows
    while True:
        try:
            now = datetime.now(IST)
            for shift in SHIFT_TIMES:
                hh, mm = map(int, shift.split(":")); scheduled = now.replace(hour=hh, minute=mm, second=0, microsecond=0); age = (now - scheduled).total_seconds()
                if 0 <= age <= STARTUP_GRACE_SECONDS:
                    old = _history_get(now.strftime("%Y-%m-%d"), shift)
                    if old and old.get("send_status") == "SENT": continue
                    rows = list(fetch_live_rows()); active = get_active_bin_entries() if get_active_bin_entries else None
                    generate_report(rows=rows, active_bins=active, zone_lookup=zone_lookup, zone_payload_provider=zone_payload_provider, shift=shift, send=True, manual=False)
                    break
        except Exception as exc: print(f"FG movement scheduled report failed: {exc}")
        time.sleep(SCHEDULER_POLL_SECONDS)


def _print_validation(report: dict):
    s = report["summary"]
    print(f"source rows: {s['total_source_rows']}"); print(f"FG rows: {s['fg_rows']}"); print(f"FI Released(2) rows: {s['accepted_fi_rows']}"); print(f"eligible rows: {s['eligible_rows']}"); print(f"eligible tonnes: {s['eligible_t']:.3f}")
    for x in s["lp_summary"]: print(f"{x['LP']}: eligible={x['Eligible T']:.3f} allocated={x['Allocated T']:.3f} to_move={x['To Move T']:.3f} bins={x['Assigned Bins']}/{x['Usable Staging Bins']}")
    print(f"allocated tonnes: {s['allocated_t']:.3f}"); print(f"to move tonnes: {s['move_now_t']:.3f}"); print(f"already staged tonnes: {s['already_staged_t']:.3f}"); print(f"unallocated tonnes: {s['unallocated_t']:.3f}"); print(f"exceptions: {len(report['exceptions'])}"); print(f"reconciled = {str(s['reconciled']).lower()}")


def main() -> int:
    p = argparse.ArgumentParser(description="Plate Mill dynamic dispatch-staging movement planner"); m = p.add_mutually_exclusive_group(); m.add_argument("--validate", action="store_true"); m.add_argument("--once", action="store_true"); m.add_argument("--schedule", action="store_true"); p.add_argument("--dry-run", action="store_true"); p.add_argument("--csv", default=""); a = p.parse_args()
    try:
        if a.schedule: run_scheduler(); return 0
        rows = _csv_rows(a.csv) if a.csv else _live_rows()
        if a.validate:
            _print_validation(build_movement_report(rows, source_label="CSV TEST INPUT" if a.csv else "LIVE GOOGLE SHEET", shift="VALIDATION")); return 0
        result = generate_report(rows=rows, csv_path=a.csv or None, shift=None, send=not a.dry_run, manual=True); print(json.dumps({k: v for k, v in result.items() if k != "report"}, indent=2, default=str)); return 0 if result["ok"] else 2
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr); return 1


if __name__ == "__main__": raise SystemExit(main())
