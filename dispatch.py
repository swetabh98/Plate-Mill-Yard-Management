from __future__ import annotations

"""Dedicated Dispatch Planning page for the Jindal Yard Manager.

Business responsibilities are intentionally separated:

* ``dispatch_suggestions_citywise.py`` forms physical truck lots. In the user-controlled
  Quick-SO and uploaded-plan truck builders the operator selects one or more customers, enters
  the Vehicle Number and required Truck Weight, then explicitly selects one or more SO Nos.
  Those selected SOs form one candidate pool when their Ship to party City matches;
  SO_ITEM remains traceability only. Only live
  Status=FG Plate / CTL Plate material is eligible, with one-bin / minimum-rehandling
  preference inside +/- 1.00 T of the requested truck weight.
* This module adds the page/API layer and derives exactly ONE loading point from
  the chosen target loading bin using only ``vehicle_sequencing.py`` yard-routing
  logic.  It does not copy/reimplement Vehicle Sequencing's LP map.
"""

import base64
import copy
import hashlib
import json
import os
import re
import yard_pg_db as sqlite3
import threading
import time
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from flask import jsonify, render_template, request, send_from_directory, session

import dispatch_suggestions_citywise as dispatch_core
import dispatch_plan_engine as plan_engine
import yard_google_sheets
from vehicle_sequencing import (
    BAY_DEFAULT_LP,
    DEFAULT_FALLBACK_LP,
    _build_lp_routing_context,
    _normalise_layout_map,
    resolve_bin_loading_point,
)

LOG = logging.getLogger(__name__)


DISPATCH_PAGE_VERSION = "2026-10-14.auto-release-prompt-v23"

# Existing Dispatch display metadata is retained for UI compatibility.
DISPATCH_ALERT_PROGRAM = os.environ.get("DISPATCH_ALERT_PROGRAM", "Yard_Dispatch_DO").strip() or "Yard_Dispatch_DO"
DISPATCH_PREPARATION_ALERT_PROGRAM = os.environ.get(
    "DISPATCH_PREPARATION_ALERT_PROGRAM", DISPATCH_ALERT_PROGRAM,
).strip() or DISPATCH_ALERT_PROGRAM
DISPATCH_ALERT_DESTINATION = os.environ.get(
    "DISPATCH_ALERT_DESTINATION", "DO TEST",
).strip() or "DO TEST"
DISPATCH_PUBLIC_BASE_URL = os.environ.get("DISPATCH_PUBLIC_BASE_URL", "").strip().rstrip("/")
DISPATCH_ALERT_TIMEOUT_SECONDS = max(3, int(os.environ.get("DISPATCH_ALERT_TIMEOUT_SECONDS", "15") or 15))
DISPATCH_ATTACHMENT_DIRNAME = "dispatch_whatsapp_attachments"

# Independent WhatsApp Gateway API (the website at port 8090, never engine 8091).
# Set these environment variables in the Yard Management process before startup.
WHATSAPP_GATEWAY_URL = os.environ.get("WHATSAPP_GATEWAY_URL", "").strip().rstrip("/")
WHATSAPP_GATEWAY_API_KEY = os.environ.get("WHATSAPP_GATEWAY_API_KEY", "").strip()
DISPATCH_WHATSAPP_GROUP_ALIAS = os.environ.get("DISPATCH_WHATSAPP_GROUP_ALIAS", "").strip().upper()


def _as_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except Exception:
        return 0.0


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return _clean(value).lower() in {"1", "true", "yes", "y", "on"}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _norm_bin(value: Any) -> str:
    return _clean(value).upper().replace(" ", "")


def _lot_so_numbers(lot: Dict[str, Any]) -> List[str]:
    """Return the stable distinct SO list represented by this lot."""
    seen = set()
    values: List[str] = []
    for item in lot.get("items") or []:
        raw = _clean(item.get("SO_No") or item.get("so_no"))
        norm = raw.upper().strip()
        if not raw or norm in seen:
            continue
        seen.add(norm)
        values.append(raw)
    if not values:
        raw = _clean(lot.get("SO_No") or lot.get("so_no"))
        if raw:
            values = [x.strip() for x in raw.split(",") if x.strip()]
    return sorted(values, key=lambda v: (0, int(v)) if str(v).isdigit() else (1, str(v)))


def _lot_so_numbers_text(lot: Dict[str, Any]) -> str:
    return ", ".join(_lot_so_numbers(lot)) or "—"


def _stable_do_key(lot: Dict[str, Any]) -> str:
    """Stable key used by the browser to keep a DO in the Created section."""
    batches = sorted(
        _clean(item.get("plate_id") or item.get("item_id"))
        for item in (lot.get("items") or [])
        if _clean(item.get("plate_id") or item.get("item_id"))
    )
    raw = "|".join([
        _lot_so_numbers_text(lot),
        _clean(lot.get("target_bin") or lot.get("loading_bin")),
        _clean(lot.get("bay")),
        f"{_as_float(lot.get('total_weight')):.3f}",
        ",".join(batches),
    ])
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]


def _lot_source_bin_count(lot: Dict[str, Any]) -> int:
    """Number of distinct source bins that hold the batches of one Suggested DO."""
    bins = {_norm_bin(b) for b in (lot.get("source_bins") or []) if _norm_bin(b)}
    if not bins:
        bins = {
            _norm_bin(item.get("bin"))
            for item in (lot.get("items") or [])
            if _norm_bin(item.get("bin"))
        }
    return len(bins)


def _lot_priority_level(lot: Dict[str, Any]) -> int:
    """Truck Load priority - only three levels exist.

    P1: One Bin Ready.
    P2: exactly two bins for the Suggested DO (same loading point or different loading points).
    P3: three or more bins for the Suggested DO (same or different loading points).
    """
    bin_count = _lot_source_bin_count(lot)
    if bin_count == 1 or lot.get("single_bin_ready"):
        return 1
    if bin_count == 2:
        return 2
    return 3


def _lot_priority_reason(lot: Dict[str, Any]) -> str:
    level = _lot_priority_level(lot)
    bin_count = _lot_source_bin_count(lot)
    if level == 1:
        return "One-Bin Ready - no Finishing movement"
    if level == 2:
        return "2 bins (same or different loading points) for one Suggested DO"
    if bin_count >= 3:
        return f"{bin_count} bins (same or different loading points) for one Suggested DO"
    return "Multiple bins - verify batch locations before loading"


def _lot_priority_label(lot: Dict[str, Any]) -> str:
    """Priority label used by the attachments: P1 / P2 / P3 for Truck Loads, NTL for NTL."""
    if lot.get("is_ntl") or _clean(lot.get("load_type")).upper() == "NTL":
        return "NTL"
    if lot.get("is_full_truck_load"):
        return f"P{_lot_priority_level(lot)}"
    return _clean(lot.get("priority_label")) or "-"


def _lot_priority_text(lot: Dict[str, Any]) -> str:
    """Priority with a short reason, e.g. 'P1 - One-Bin Ready', 'P2 - 2 Bins', 'P3 - 4 Bins'."""
    label = _lot_priority_label(lot)
    if label == "P1":
        return "P1 - One-Bin Ready"
    if label == "P2":
        return "P2 - 2 Bins"
    if label == "P3":
        bin_count = _lot_source_bin_count(lot)
        return f"P3 - {bin_count} Bins" if bin_count >= 3 else "P3 - Multiple Bins"
    return label


def _priority_sort_key(lot: Dict[str, Any]):
    actual = _as_float(lot.get("total_weight"))
    is_truck = bool(lot.get("is_full_truck_load"))
    is_ntl = bool(lot.get("is_ntl"))
    is_suggested = bool(lot.get("is_suggested_do"))
    one_bin = bool(is_suggested and lot.get("single_bin_ready"))
    move_count = int(lot.get("move_count") or len(lot.get("move_suggestions") or []))
    if is_truck:
        # Truck Loads: P1, P2, P3 only. Inside the same priority the heavier load comes first.
        return (
            _lot_priority_level(lot) - 1,
            -actual,
            move_count,
            _as_float(lot.get("move_weight")),
            _clean(lot.get("SO_No") or lot.get("so_no")),
            _clean(lot.get("target_bin") or lot.get("loading_bin")),
        )
    if is_ntl and one_bin:
        group = 3
    elif is_ntl:
        group = 4
    else:
        group = 5
    return (
        group,
        0 if one_bin else move_count,
        _as_float(lot.get("move_weight")),
        -actual,
        _clean(lot.get("SO_No") or lot.get("so_no")),
        _clean(lot.get("target_bin") or lot.get("loading_bin")),
    )


def _attach_priority_fields(lot: Dict[str, Any]) -> None:
    if lot.get("is_ntl"):
        lot["priority_level"] = 90
        lot["priority_label"] = "NTL"
        lot["priority_reason"] = _clean(lot.get("ntl_reason")) or "Non-Truck Load - legacy suggestion outside the approved 32 T / 40 T bands"
        return
    if not lot.get("is_full_truck_load"):
        lot["priority_level"] = 99
        lot["priority_label"] = "Exception"
        lot["priority_reason"] = _clean(lot.get("exception_reason")) or "Unable to form a valid Suggested DO"
        return
    level = _lot_priority_level(lot)
    lot["priority_level"] = level
    lot["priority_label"] = f"P{level}"
    lot["priority_reason"] = _lot_priority_reason(lot)


def _normalise_truck_lot(lot: Dict[str, Any]) -> bool:
    """Classify a generated lot without changing legacy automatic planning.

    Legacy/global suggestions keep the approved 32 T / 40 T bands.  A manual user-selected
    lot (``lot_kind == USER_SELECTED``) instead uses the operator-entered target and the
    +/- 1.00 T band already stored by the dispatch core.
    """
    actual = max(0.0, _as_float(lot.get("total_weight")))
    requested = _as_float(lot.get("requested_truck_capacity_t"))
    manual_requested = bool(_clean(lot.get("lot_kind")).upper() == "USER_SELECTED" and requested > 0.0)

    if manual_requested:
        band_min = _as_float(lot.get("allowed_min_tons"))
        band_max = _as_float(lot.get("allowed_max_tons"))
        if band_min <= 0.0 or band_max <= 0.0:
            band_min, band_max = dispatch_core.requested_truck_band(requested)
        nominal = requested
    else:
        nominal = float(dispatch_core.truck_class_for_weight(actual) or 0.0)
        band_min, band_max = dispatch_core.TRUCK_LOAD_BANDS.get(nominal, (0.0, 0.0))

    dimension_classes = {
        _clean(item.get("dimension_class") or dispatch_core._batch_dimension_class(item.get("length"), item.get("width"))).upper()
        for item in (lot.get("items") or [])
        if _clean(item.get("dimension_class") or dispatch_core._batch_dimension_class(item.get("length"), item.get("width")))
    }
    # Normal and ODC material remain separated by default.  The only approved
    # exception is an explicitly user-enabled ODC truck that uses shorter/Normal
    # plates solely as top-up because ODC-only material could not complete the
    # requested truck window.
    odc_short_topup_used = bool(lot.get("odc_short_topup_used"))
    approved_mixed_odc = bool(
        odc_short_topup_used
        and "ODC" in dimension_classes
        and "NORMAL" in dimension_classes
    )
    dimension_conflict = len(dimension_classes) > 1 and not approved_mixed_odc
    in_band = bool(nominal > 0.0 and band_min - 1e-9 <= actual <= band_max + 1e-9)
    is_truck = bool(in_band and not dimension_conflict)
    # Manual user-selected builders never create NTL. Legacy suggestions retain the old NTL behavior.
    is_ntl = bool(actual > 0.0 and not is_truck and not dimension_conflict and not manual_requested)
    is_suggested = bool(is_truck or is_ntl)

    if approved_mixed_odc or "ODC" in dimension_classes:
        vehicle_type = "ODC"
    else:
        vehicle_type = next(iter(dimension_classes), _clean(lot.get("vehicle_type")) or "Normal").title()
        if vehicle_type.upper() == "ODC":
            vehicle_type = "ODC"
    lot["vehicle_type"] = vehicle_type

    if is_truck:
        lot["target_tons"] = nominal
        lot["truck_class_tons"] = nominal
        lot["requested_truck_capacity_t"] = requested if manual_requested else lot.get("requested_truck_capacity_t")
        lot["allowed_min_tons"] = band_min
        lot["allowed_max_tons"] = band_max
        lot["load_type"] = "TRUCK"
        lot["load_label"] = "Truck Load"
        lot["ntl_reason"] = ""
        if _clean(lot.get("lot_kind")) == "CITY_REMAINDER":
            lot["lot_kind"] = "CUSTOMER"
    elif is_ntl:
        lot["target_tons"] = 0.0
        lot["truck_class_tons"] = 0.0
        lot["allowed_min_tons"] = 0.0
        lot["allowed_max_tons"] = 0.0
        lot["load_type"] = "NTL"
        lot["load_label"] = "NTL (Non-Truck Load)"
        lot["ntl_reason"] = (
            f"Legacy suggested weight {actual:.2f} T is outside the approved 32 T band "
            "(31.00-33.00 T) and 40 T band (39.00-41.00 T)."
        )
    else:
        lot["target_tons"] = nominal if manual_requested else 0.0
        lot["truck_class_tons"] = nominal if manual_requested else 0.0
        lot["allowed_min_tons"] = band_min if manual_requested else 0.0
        lot["allowed_max_tons"] = band_max if manual_requested else 0.0
        lot["load_type"] = "EXCEPTION"
        if dimension_conflict:
            lot["dimension_conflict"] = True
            lot["dimension_conflict_reason"] = "Normal and ODC plates cannot share one vehicle unless the operator enables the approved ODC short-material top-up option."
            lot["exception_reason"] = lot["dimension_conflict_reason"]
        elif manual_requested:
            lot["exception_reason"] = f"No whole-batch load falls inside {band_min:.2f}-{band_max:.2f} T for the requested {nominal:.2f} T truck."
        else:
            lot["exception_reason"] = "The lot has no positive dispatch weight."

    lot["_dispatchable_full"] = bool(is_truck)
    lot["_dispatchable_suggestion"] = bool(is_suggested)
    lot["is_full_truck_load"] = bool(is_truck)
    lot["is_ntl"] = bool(is_ntl)
    lot["is_suggested_do"] = bool(is_suggested)
    target = _as_float(lot.get("target_tons"))
    lot["utilization_pct"] = round((actual / target) * 100.0, 1) if is_truck and target > 0 else 0.0
    return bool(is_suggested)

def _routing_material_rows(assigned_bins: Dict[str, List[dict]]) -> List[dict]:
    """Translate dispatch items into the minimal VS routing-context shape."""
    rows: List[dict] = []
    for bin_code, items in (assigned_bins or {}).items():
        for item in items or []:
            rows.append({
                "batch_storage_bin": item.get("bin") or bin_code,
                "slocation": item.get("SLocation") or item.get("slocation") or "",
                "qty": _as_float(item.get("weight")),
            })
    return rows


def _target_bin_for_lot(lot: Dict[str, Any]) -> str:
    """Return the single bin selected by the dispatch core for this lot."""
    target = _norm_bin(lot.get("target_bin") or lot.get("loading_bin"))
    if target:
        return target

    # Compatibility fallback for any older core payload.
    items = lot.get("items") or []
    try:
        target = dispatch_core._choose_target_bin_for_lot(items)
    except Exception:
        target = ""
    if target:
        return _norm_bin(target)

    for item in items:
        b = _norm_bin(item.get("bin"))
        if b:
            return b
    return ""


def _suggest_loading_point_for_lot(
    lot: Dict[str, Any],
    layout_map: Dict[str, Dict[str, Any]],
    routing_context: Dict[str, Any],
) -> Dict[str, Any]:
    """Attach one LP and Finishing plan to every Suggested DO, including NTL.

    Truck Loads and NTLs receive the same target-bin, loading-point and batch-movement
    planning. Only true invalid exceptions remain without an artificial loading plan.
    """
    source_bins = sorted({
        _norm_bin(item.get("bin"))
        for item in (lot.get("items") or [])
        if _norm_bin(item.get("bin"))
    })
    source_bays = sorted({dispatch_core._bay_of_bin(b) or "OTHER" for b in source_bins})
    is_suggested = bool(lot.get("_dispatchable_suggestion") or lot.get("is_suggested_do"))

    if not is_suggested:
        enriched_items: List[dict] = []
        for raw_item in lot.get("items") or []:
            item = dict(raw_item)
            item["target_loading_bin"] = None
            item["suggested_loading_point"] = None
            item["handling_action"] = "NONE"
            item["handling_instruction"] = ""
            enriched_items.append(item)
        return {
            "target_bin": None,
            "loading_bin": None,
            "source_bins": source_bins,
            "source_bays": source_bays,
            "suggested_loading_point": None,
            "loading_point_distribution": {},
            "loading_point_reason": "",
            "loading_point_assignment_method": None,
            "loading_point_data_warning": False,
            "items": enriched_items,
            "finishing_moves": [],
            "move_suggestions": [],
            "move_count": 0,
            "move_weight": 0.0,
            "single_bin_ready": False,
            "consolidation_required": False,
        }

    target_bin = _target_bin_for_lot(lot)
    target_bay = dispatch_core._bay_of_bin(target_bin) if target_bin else ""
    bay = target_bay or _clean(lot.get("bay")).upper() or "OTHER"
    route = resolve_bin_loading_point(
        target_bin,
        layout_map,
        routing_context,
        None,
    ) if target_bin else {}

    suggested = _clean(route.get("loading_point"))
    assignment_method = _clean(route.get("assignment_method")) or "BAY_DEFAULT"
    data_warning = bool(route.get("data_quality_warning"))

    if not suggested:
        suggested = BAY_DEFAULT_LP.get(bay) or DEFAULT_FALLBACK_LP
        assignment_method = "BAY_DEFAULT"

    enriched_items: List[dict] = []
    finishing_moves: List[dict] = []
    for raw_item in lot.get("items") or []:
        item = dict(raw_item)
        current_bin = _norm_bin(item.get("bin"))
        batch_id = _clean(item.get("plate_id") or item.get("item_id"))
        weight = max(0.0, _as_float(item.get("weight")))

        if current_bin and target_bin and current_bin == target_bin:
            action = "KEEP"
            instruction = f"Keep at {current_bin} — already in the selected loading bin."
        elif current_bin and target_bin:
            action = "MOVE"
            current_bay = dispatch_core._bay_of_bin(current_bin) or "OTHER"
            cross_bay = bool(current_bay != bay)
            if cross_bay:
                instruction = (
                    f"Move batch {batch_id} from {current_bin} ({current_bay}) to {target_bin} ({bay}) "
                    "so this truck load is kept in one loading bin."
                )
            else:
                instruction = (
                    f"Move batch {batch_id} from {current_bin} to {target_bin} "
                    "so this truck load is kept in one loading bin."
                )
            finishing_moves.append({
                "plate_id": batch_id,
                "item_id": batch_id,
                "SO_No": _clean(item.get("SO_No") or item.get("so_no")),
                "SO_ITEM": _clean(item.get("SO_ITEM") or item.get("so_item")),
                "weight": round(weight, 3),
                "from_bin": current_bin,
                "to_bin": target_bin,
                "from_bay": dispatch_core._bay_of_bin(current_bin) or "OTHER",
                "to_bay": bay,
                "cross_bay": bool((dispatch_core._bay_of_bin(current_bin) or "OTHER") != bay),
                "bay": bay,
                "instruction": instruction,
            })
        else:
            action = "CHECK"
            instruction = "Storage bin is unavailable; verify the batch location before DO creation."

        item["target_loading_bin"] = target_bin or None
        item["suggested_loading_point"] = suggested or None
        item["handling_action"] = action
        item["handling_instruction"] = instruction
        enriched_items.append(item)

    move_weight = round(sum(_as_float(m.get("weight")) for m in finishing_moves), 3)
    move_count = len(finishing_moves)
    single_bin_ready = bool(target_bin and len(source_bins) == 1 and move_count == 0)
    reason = (
        f"{suggested} is the Vehicle Sequencing loading point for the selected loading bin "
        f"{target_bin} in the {bay or 'current'} bay."
    ) if target_bin else (
        f"{suggested} is the Vehicle Sequencing fallback for the {bay or 'current'} bay because "
        "a target loading bin could not be resolved."
    )

    return {
        "target_bin": target_bin or None,
        "loading_bin": target_bin or None,
        "source_bins": source_bins,
        "source_bays": source_bays,
        "bay": bay,
        "suggested_loading_point": suggested or None,
        "loading_point_distribution": {
            suggested: round(_as_float(lot.get("total_weight")), 3)
        } if suggested else {},
        "loading_point_reason": reason,
        "loading_point_assignment_method": assignment_method,
        "loading_point_data_warning": data_warning,
        "items": enriched_items,
        "finishing_moves": finishing_moves,
        "move_suggestions": finishing_moves,
        "move_count": move_count,
        "move_weight": move_weight,
        "single_bin_ready": single_bin_ready,
        "consolidation_required": bool(move_count),
    }


def _enrich_dispatch_payload(
    payload: Dict[str, Any],
    assigned_bins: Dict[str, List[dict]],
    zones: List[dict],
) -> Dict[str, Any]:
    layout_map = _normalise_layout_map(zones or [])
    routing_context = _build_lp_routing_context(
        layout_map,
        _routing_material_rows(assigned_bins),
    )

    units: List[dict] = []
    for raw_lot in payload.get("units") or []:
        lot = dict(raw_lot)
        _normalise_truck_lot(lot)
        route = _suggest_loading_point_for_lot(lot, layout_map, routing_context)
        lot.update(route)

        actual = _as_float(lot.get("total_weight"))
        target = _as_float(lot.get("target_tons"))
        lot["is_full_truck_load"] = bool(lot.get("_dispatchable_full"))
        lot["is_suggested_do"] = bool(lot.get("_dispatchable_suggestion"))
        lot["utilization_pct"] = round((actual / target) * 100.0, 1) if lot["is_full_truck_load"] and target > 0 else 0.0
        lot.pop("_dispatchable_full", None)
        lot.pop("_dispatchable_suggestion", None)

        if not lot.get("so_item_weights"):
            lot["so_item_weights"] = dispatch_core._so_item_weight_breakdown(lot.get("items") or [])
        if not lot.get("vehicle_type"):
            lot["vehicle_type"] = "ODC" if any(
                _clean(item.get("dimension_class")).upper() == "ODC"
                for item in (lot.get("items") or [])
            ) else "Normal"

        _attach_priority_fields(lot)
        lot["do_key"] = _stable_do_key(lot)
        units.append(lot)

    units.sort(key=_priority_sort_key)
    suggested_index = 0
    exception_index = 0
    for lot in units:
        if lot.get("is_suggested_do"):
            suggested_index += 1
            display_id = f"DO-{suggested_index:02d}"
        else:
            exception_index += 1
            display_id = f"IL-{exception_index:02d}"
        lot["load_id"] = display_id
        lot["delivery_order_id"] = display_id

    suggested_lots = [u for u in units if u.get("is_suggested_do")]
    truck_lots = [u for u in suggested_lots if u.get("is_full_truck_load")]
    ntl_lots = [u for u in suggested_lots if u.get("is_ntl")]
    exception_lots = [u for u in units if not u.get("is_suggested_do")]
    one_bin = [u for u in suggested_lots if u.get("single_bin_ready")]
    consolidation = [u for u in suggested_lots if u.get("consolidation_required")]
    odc_lots = [u for u in suggested_lots if _clean(u.get("vehicle_type")).upper() == "ODC"]
    normal_lots = [u for u in suggested_lots if _clean(u.get("vehicle_type")).upper() == "NORMAL"]
    weighted_util = sum(_as_float(u.get("utilization_pct")) for u in truck_lots)

    source_summary = payload.get("source_summary") if isinstance(payload.get("source_summary"), dict) else {}
    ready_dispatch_weight = _as_float(source_summary.get("ready_dispatch_weight"))
    suggested_weight = sum(_as_float(u.get("total_weight")) for u in suggested_lots)
    if ready_dispatch_weight <= 0:
        ready_dispatch_weight = suggested_weight + sum(_as_float(u.get("total_weight")) for u in exception_lots)

    return {
        "ok": True,
        "version": DISPATCH_PAGE_VERSION,
        "units": units,
        "wip_opportunities": [],
        "summary": {
            "full_truck_loads": len(truck_lots),
            "truck_loads": len(truck_lots),
            "ntl_loads": len(ntl_lots),
            "suggested_do_count": len(suggested_lots),
            "single_bin_loads": len(one_bin),
            "consolidation_loads": len(consolidation),
            "incomplete_truck_loads": len(exception_lots),
            "remainder_lots": len(ntl_lots),
            "odc_loads": len(odc_lots),
            "normal_loads": len(normal_lots),
            "planned_weight": round(suggested_weight, 3),
            "suggested_do_weight": round(suggested_weight, 3),
            "ready_dispatch_weight": round(ready_dispatch_weight, 3),
            "unplanned_ready_weight": round(max(0.0, ready_dispatch_weight - suggested_weight), 3),
            "planned_ready_pct": round((suggested_weight / ready_dispatch_weight) * 100.0, 1) if ready_dispatch_weight else 0.0,
            "incomplete_weight": round(sum(_as_float(u.get("total_weight")) for u in exception_lots), 3),
            "remainder_weight": round(sum(_as_float(u.get("total_weight")) for u in ntl_lots), 3),
            "batch_count": int(source_summary.get("ready_dispatch_batches") or sum(int(u.get("count") or 0) for u in units)),
            "average_utilization_pct": round(weighted_util / len(truck_lots), 1) if truck_lots else 0.0,
            "finishing_move_batches": sum(int(u.get("move_count") or 0) for u in suggested_lots),
            "finishing_move_weight": round(sum(_as_float(u.get("move_weight")) for u in suggested_lots), 3),
            "wip_opportunity_count": 0,
            "loading_points_used": sorted({
                _clean(u.get("suggested_loading_point"))
                for u in suggested_lots
                if _clean(u.get("suggested_loading_point"))
            }),
        },
        "rules": {
            "lot_boundary": "For dated plans, SO No is the hard physical truck-pool boundary. Sold-to, Ship-to, destination and vehicle type remain mandatory boundaries; bay is not a truck-pool boundary.",
            "so_item_rule": "SO_ITEM is traceability only. Live-FG material from different SO Items of the same SO No may be combined in one dated-plan Suggested DO. Different SO numbers are never combined.",
            "truck_capacities_tons": [32.0, 40.0],
            "full_load_rule": "Real vehicles are 32 T and 40 T. Valid whole-batch bands are 31.00-33.00 T for a 32 T truck and 39.00-41.00 T for a 40 T truck.",
            "payment_rule": "Payment Status is shown for information only and does not block Dispatch planning.",
            "fi_rule": "FI Status is shown for information only and does not block Dispatch planning.",
            "fg_rule": "Only material whose live Google Sheet Status column is exactly FG is eligible. No other status column is used for Dispatch FG/WIP classification.",
            "vehicle_type_rule": "Normal vehicles receive Normal plates only. ODC vehicles remain ODC-only by default; in the user-controlled truck builders, shorter/Normal plates may be used only when the operator explicitly enables ODC short-material top-up and ODC-only material cannot complete the requested load.",
            "priority_rule": "Only three priorities: P1 One-Bin Ready; P2 two bins (same or different loading points) for one Suggested DO; P3 three or more bins (same or different loading points) for one Suggested DO. NTLs remain Suggested DOs with the same Finishing planning features.",
            "bin_rule": "Bay is not a truck-pool boundary. One-Bin Ready remains first priority; otherwise the planner chooses one target bin and minimizes total batch movements, including cross-bay moves when required.",
            "loading_point_source": "vehicle_sequencing.py target-bin routing only",
            "whatsapp_program": DISPATCH_ALERT_PROGRAM,
            "whatsapp_destination": DISPATCH_ALERT_DESTINATION,
        },
    }



# -----------------------------------------------------------------------------
# Date-wise Dispatch plan persistence
# -----------------------------------------------------------------------------
_PLAN_DB_LOCK = threading.RLock()
_WHATSAPP_SEND_LOCK = threading.RLock()
IST_TZ = timezone(timedelta(hours=5, minutes=30))
PLAN_STATUSES = {"DRAFT", "FROZEN", "SUPERSEDED", "CANCELLED"}
PREPARATION_NOTIFICATION = "PREPARATION_PLAN"

# Guards the one-time CREATE TABLE/ALTER TABLE/CREATE INDEX schema setup, so
# ordinary Dispatch requests (_load_plan, _load_plan_rows, _list_plans,
# _load_created_orders, ...) never repeat schema migration statements.
_dispatch_schema_ready_paths: set[str] = set()
_dispatch_schema_lock = threading.Lock()

# Version-aware guard for the expensive Draft-plan rebuild
# (reconcile_plan_rows / build_dispatch_suggestions_from_items /
# _enrich_dispatch_payload / attach_lot_plan_trace / persistence / audit).
# Keyed by plan_id -> (plan_version, source_version) already reconciled, so
# repeated page loads of the SAME Draft plan against an UNCHANGED Google
# source_version reuse the already persisted plan instead of rebuilding it.
_dispatch_plan_rebuild_cache: Dict[int, Tuple[int, int]] = {}
_dispatch_plan_rebuild_lock = threading.RLock()
# Prepared normal-GET payloads. Key includes all persisted state that can change
# the response plus Yard source_version; writes naturally invalidate by changing
# one of these cheap signatures.
_dispatch_read_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
_dispatch_read_cache_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _now_ist() -> datetime:
    return datetime.now(IST_TZ)


def _created_db_path(app: Any) -> str:
    configured = _clean(os.environ.get("DISPATCH_STATE_DB_PATH"))
    if configured:
        path = configured
    else:
        instance_path = _clean(getattr(app, "instance_path", "")) or os.path.join(os.path.dirname(__file__), "instance")
        os.makedirs(instance_path, exist_ok=True)
        path = os.path.join(instance_path, "dispatch_state.sqlite3")
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    return path


def _attachment_dir(app: Any) -> str:
    root = _clean(getattr(app, "instance_path", "")) or os.path.join(os.path.dirname(__file__), "instance")
    path = os.path.join(root, DISPATCH_ATTACHMENT_DIRNAME)
    os.makedirs(path, exist_ok=True)
    return path


def _plan_storage_dir(app: Any) -> str:
    root = _clean(getattr(app, "instance_path", "")) or os.path.join(os.path.dirname(__file__), "instance")
    path = os.path.join(root, "dispatch_plans")
    os.makedirs(path, exist_ok=True)
    return path


def _db_connect(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def _ensure_dispatch_schema(db_path: str) -> None:
    """Add all plan tables/columns without deleting any existing Dispatch data.

    The actual CREATE/ALTER/INDEX work below runs at most once per db_path
    per process; every other caller (_load_plan, _load_plan_rows,
    _list_plans, _load_created_orders, ...) becomes a cheap no-op check.
    """
    if db_path in _dispatch_schema_ready_paths:
        return
    with _dispatch_schema_lock:
        if db_path in _dispatch_schema_ready_paths:
            return
        _run_dispatch_schema_migration(db_path)
        _dispatch_schema_ready_paths.add(db_path)


def _run_dispatch_schema_migration(db_path: str) -> None:
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        try:
            con.execute("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS dispatch_plans (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                loading_date TEXT NOT NULL,
                version INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'DRAFT',
                uploaded_at TEXT NOT NULL,
                uploaded_by TEXT,
                original_filename TEXT NOT NULL,
                stored_filename TEXT NOT NULL,
                file_hash TEXT NOT NULL,
                file_stats_json TEXT,
                plan_weight REAL NOT NULL DEFAULT 0,
                reconciliation_json TEXT,
                comparison_json TEXT,
                confirmed_at TEXT,
                superseded_at TEXT,
                UNIQUE(loading_date, version)
            );

            CREATE INDEX IF NOT EXISTS idx_dispatch_plans_date
                ON dispatch_plans(loading_date, version DESC);
            CREATE INDEX IF NOT EXISTS idx_dispatch_plans_hash
                ON dispatch_plans(loading_date, file_hash);

            CREATE TABLE IF NOT EXISTS dispatch_plan_rows (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                plan_id INTEGER NOT NULL,
                source_row INTEGER NOT NULL,
                product TEXT,
                sold_to_code TEXT,
                ship_to_code TEXT,
                sold_to_name TEXT,
                ship_to_name TEXT,
                city TEXT,
                odc TEXT,
                so_no TEXT,
                so_item TEXT,
                planned_weight REAL NOT NULL DEFAULT 0,
                piece_weight REAL NOT NULL DEFAULT 0,
                match_status TEXT NOT NULL DEFAULT 'PENDING',
                match_detail_json TEXT,
                FOREIGN KEY(plan_id) REFERENCES dispatch_plans(id) ON DELETE RESTRICT
            );
            CREATE INDEX IF NOT EXISTS idx_dispatch_plan_rows_plan ON dispatch_plan_rows(plan_id, source_row);
            CREATE INDEX IF NOT EXISTS idx_dispatch_plan_rows_so ON dispatch_plan_rows(plan_id, so_no, so_item);

            CREATE TABLE IF NOT EXISTS dispatch_suggested_orders (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                plan_id INTEGER NOT NULL,
                do_key TEXT NOT NULL,
                display_do_id TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SUGGESTED',
                is_full INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                frozen_at TEXT,
                UNIQUE(plan_id, do_key),
                FOREIGN KEY(plan_id) REFERENCES dispatch_plans(id) ON DELETE RESTRICT
            );
            CREATE INDEX IF NOT EXISTS idx_dispatch_suggestions_plan ON dispatch_suggested_orders(plan_id, status, is_full);
            CREATE INDEX IF NOT EXISTS idx_dispatch_suggestions_key ON dispatch_suggested_orders(do_key);

            CREATE TABLE IF NOT EXISTS dispatch_plan_notifications (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                plan_id INTEGER NOT NULL,
                notification_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'NOT_SENT',
                sent_at TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                response TEXT,
                attachment_filename TEXT,
                UNIQUE(plan_id, notification_type),
                FOREIGN KEY(plan_id) REFERENCES dispatch_plans(id) ON DELETE RESTRICT
            );

            CREATE TABLE IF NOT EXISTS dispatch_plan_audit (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                plan_id INTEGER,
                event_type TEXT NOT NULL,
                event_at TEXT NOT NULL,
                actor TEXT,
                details_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_dispatch_audit_plan ON dispatch_plan_audit(plan_id, event_at);

            CREATE TABLE IF NOT EXISTS dispatch_created_orders (
                do_key TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                whatsapp_status TEXT NOT NULL DEFAULT 'NOT_SENT',
                whatsapp_sent_at TEXT,
                whatsapp_attempts INTEGER NOT NULL DEFAULT 0,
                whatsapp_last_error TEXT,
                whatsapp_response TEXT,
                attachment_filename TEXT
            );

            CREATE TABLE IF NOT EXISTS dispatch_created_order_batch_state (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                do_key TEXT NOT NULL,
                material_identity TEXT NOT NULL,
                batch_id TEXT,
                so_no TEXT,
                so_item TEXT,
                original_weight REAL NOT NULL DEFAULT 0,
                original_bin TEXT,
                state TEXT NOT NULL DEFAULT 'ACTIVE',
                released_at TEXT,
                released_by TEXT,
                release_reason TEXT,
                updated_at TEXT NOT NULL,
                UNIQUE(do_key, material_identity)
            );
            CREATE INDEX IF NOT EXISTS idx_dispatch_batch_state_do
                ON dispatch_created_order_batch_state(do_key, state);
            CREATE INDEX IF NOT EXISTS idx_dispatch_batch_state_so
                ON dispatch_created_order_batch_state(so_no, state);
            """
        )
        cols = {row[1] for row in con.execute("PRAGMA table_info(dispatch_created_orders)").fetchall()}
        migrations = {
            "whatsapp_status": "TEXT NOT NULL DEFAULT 'NOT_SENT'",
            "whatsapp_sent_at": "TEXT",
            "whatsapp_attempts": "INTEGER NOT NULL DEFAULT 0",
            "whatsapp_last_error": "TEXT",
            "whatsapp_response": "TEXT",
            "attachment_filename": "TEXT",
            "vehicle_number": "TEXT",
            "loading_date": "TEXT",
            "plan_id": "INTEGER",
            "plan_version": "INTEGER",
            "display_do_id": "TEXT",
            "is_restored": "INTEGER NOT NULL DEFAULT 0",
            "restored_at": "TEXT",
        }
        for name, ddl in migrations.items():
            if name not in cols:
                con.execute(f"ALTER TABLE dispatch_created_orders ADD COLUMN {name} {ddl}")
        con.commit()


def _actor() -> str:
    try:
        for key in ("username", "user_name", "email", "user", "name"):
            value = session.get(key)
            if value:
                return _clean(value)[:160]
    except Exception:
        pass
    return ""


def _audit(db_path: str, plan_id: Optional[int], event_type: str, details: Optional[Dict[str, Any]] = None) -> None:
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        con.execute(
            "INSERT INTO dispatch_plan_audit(plan_id,event_type,event_at,actor,details_json) VALUES (?,?,?,?,?)",
            (plan_id, event_type, _now_iso(), _actor(), json.dumps(details or {}, ensure_ascii=False, default=str)),
        )
        con.commit()


def _json_load(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except Exception:
        return default


def _row_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def _load_plan(db_path: str, plan_id: int) -> Optional[Dict[str, Any]]:
    _ensure_dispatch_schema(db_path)
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        row = con.execute("SELECT * FROM dispatch_plans WHERE id=?", (int(plan_id),)).fetchone()
    if not row:
        return None
    out = dict(row)
    out["file_stats"] = _json_load(out.pop("file_stats_json", None), {})
    out["reconciliation"] = _json_load(out.pop("reconciliation_json", None), {})
    out["comparison"] = _json_load(out.pop("comparison_json", None), {})
    return out


def _load_plan_rows(db_path: str, plan_id: int) -> List[Dict[str, Any]]:
    _ensure_dispatch_schema(db_path)
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        rows = con.execute("SELECT * FROM dispatch_plan_rows WHERE plan_id=? ORDER BY source_row,id", (int(plan_id),)).fetchall()
    out: List[Dict[str, Any]] = []
    for raw in rows:
        item = dict(raw)
        detail = _json_load(item.pop("match_detail_json", None), {})
        if isinstance(detail, dict):
            # Saved reconciliation values are merged only for display; stored source fields remain authoritative.
            for key, value in detail.items():
                if key not in {"id", "plan_id", "source_row", "planned_weight"}:
                    item[key] = value
        out.append(item)
    return out


def _list_plans(db_path: str, limit: int = 120) -> List[Dict[str, Any]]:
    _ensure_dispatch_schema(db_path)
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        rows = con.execute(
            """
            SELECT p.*,
                   (SELECT COUNT(*) FROM dispatch_suggested_orders s WHERE s.plan_id=p.id AND s.is_full=1 AND s.status NOT IN ('STALE_DRAFT')) AS suggested_count,
                   (SELECT COUNT(*) FROM dispatch_created_orders c WHERE c.plan_id=p.id AND COALESCE(c.is_restored,0)=0) AS created_count
            FROM dispatch_plans p
            ORDER BY p.loading_date DESC, p.version DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["file_stats"] = _json_load(item.pop("file_stats_json", None), {})
        rec = _json_load(item.pop("reconciliation_json", None), {})
        item["summary"] = rec.get("summary", {}) if isinstance(rec, dict) else {}
        item.pop("comparison_json", None)
        result.append(item)
    return result


def _load_notification(db_path: str, plan_id: int, notification_type: str = PREPARATION_NOTIFICATION) -> Dict[str, Any]:
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        row = con.execute(
            "SELECT * FROM dispatch_plan_notifications WHERE plan_id=? AND notification_type=?",
            (int(plan_id), notification_type),
        ).fetchone()
    return dict(row) if row else {
        "plan_id": int(plan_id), "notification_type": notification_type, "status": "NOT_SENT",
        "attempts": 0, "sent_at": None, "last_error": "", "response": "", "attachment_filename": "",
    }


def _load_suggestions(db_path: str, plan_id: int, *, include_stale: bool = False) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM dispatch_suggested_orders WHERE plan_id=?"
    params: List[Any] = [int(plan_id)]
    if not include_stale:
        sql += " AND status <> 'STALE_DRAFT'"
    sql += " ORDER BY is_full DESC, display_do_id, id"
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        rows = con.execute(sql, params).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["lot"] = _json_load(item.pop("snapshot_json", None), {})
        out.append(item)
    return out


def _load_suggestion_by_key(db_path: str, do_key: str) -> Optional[Dict[str, Any]]:
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        row = con.execute("SELECT * FROM dispatch_suggested_orders WHERE do_key=? ORDER BY id DESC LIMIT 1", (_clean(do_key),)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["lot"] = _json_load(item.pop("snapshot_json", None), {})
    return item


def _load_created_orders(db_path: str, *, loading_date: Optional[str] = None, plan_id: Optional[int] = None, include_restored: bool = False) -> Dict[str, Any]:
    _ensure_dispatch_schema(db_path)
    where = ["1=1"]
    params: List[Any] = []
    if loading_date:
        where.append("loading_date=?")
        params.append(loading_date)
    if plan_id:
        where.append("plan_id=?")
        params.append(int(plan_id))
    if not include_restored:
        where.append("COALESCE(is_restored,0)=0")
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        rows = con.execute(
            f"""
            SELECT do_key,created_at,snapshot_json,whatsapp_status,whatsapp_sent_at,
                   whatsapp_attempts,whatsapp_last_error,whatsapp_response,attachment_filename,
                   vehicle_number,loading_date,plan_id,plan_version,display_do_id,
                   COALESCE(is_restored,0) AS is_restored,restored_at
            FROM dispatch_created_orders WHERE {' AND '.join(where)} ORDER BY created_at DESC
            """,
            params,
        ).fetchall()
    out: Dict[str, Any] = {}
    for row in rows:
        rec = dict(row)
        snapshot = _json_load(rec.pop("snapshot_json", None), {})
        rec["lot"] = snapshot
        filename = _clean(rec.get("attachment_filename"))
        rec["attachment_url"] = f"/dispatch/whatsapp-attachment/{filename}" if filename else ""
        out[str(rec.pop("do_key"))] = rec
    return out


def _load_created_order(db_path: str, do_key: str) -> Optional[Dict[str, Any]]:
    records = _load_created_orders(db_path, include_restored=True)
    rec = records.get(_clean(do_key))
    if rec:
        return {"do_key": _clean(do_key), **rec}
    return None


def _created_batch_state_map(db_path: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Return persisted per-Created-DO batch reservation state.

    Old Created DOs have no row in this table and therefore remain ACTIVE by default.
    Only an explicit RELEASED state removes that exact DO/material reservation.
    """
    _ensure_dispatch_schema(db_path)
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        rows = con.execute(
            """
            SELECT do_key,material_identity,batch_id,so_no,so_item,original_weight,original_bin,
                   state,released_at,released_by,release_reason,updated_at
            FROM dispatch_created_order_batch_state
            """
        ).fetchall()
    return {
        (_clean(row["do_key"]), _clean(row["material_identity"]).upper()): dict(row)
        for row in rows
        if _clean(row["do_key"]) and _clean(row["material_identity"])
    }


def _activate_created_order_batches(db_path: str, do_key: str, lot: Dict[str, Any]) -> None:
    """Mark every physical batch in a newly/re-created DO as actively reserved.

    Re-creating the same DO key after a restore intentionally re-activates its batch rows.
    Existing historical Created DOs without state rows are still treated as ACTIVE by the
    reservation reader, so this migration is safe without a destructive backfill.
    """
    now = _now_iso()
    rows: List[Tuple[str, str, str, str, str, float, str]] = []
    seen: set[str] = set()
    for item in (lot or {}).get("items") or []:
        ident = dispatch_core.quick_material_identity(item).upper()
        if not ident or ident in seen:
            continue
        seen.add(ident)
        rows.append((
            _clean(do_key), ident,
            _clean(item.get("plate_id") or item.get("item_id")),
            dispatch_core._norm_so_no(item.get("SO_No") or item.get("so_no")),
            dispatch_core._norm_so_item(item.get("SO_ITEM") or item.get("so_item")),
            round(max(0.0, _as_float(item.get("weight"))), 3),
            _norm_bin(item.get("bin")),
        ))
    if not rows:
        return
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        for row in rows:
            con.execute(
                """
                INSERT INTO dispatch_created_order_batch_state(
                  do_key,material_identity,batch_id,so_no,so_item,original_weight,original_bin,
                  state,released_at,released_by,release_reason,updated_at
                ) VALUES (?,?,?,?,?,?,?,'ACTIVE',NULL,NULL,NULL,?)
                ON CONFLICT(do_key,material_identity) DO UPDATE SET
                  batch_id=excluded.batch_id,
                  so_no=excluded.so_no,
                  so_item=excluded.so_item,
                  original_weight=excluded.original_weight,
                  original_bin=excluded.original_bin,
                  state='ACTIVE',
                  released_at=NULL,
                  released_by=NULL,
                  release_reason=NULL,
                  updated_at=excluded.updated_at
                """,
                (*row, now),
            )
        con.commit()


def _load_quick_created_orders(db_path: str) -> Dict[str, Any]:
    """Created DOs made through the manual Quick SO Dispatch workflow."""
    all_records = _load_created_orders(db_path)
    return {
        key: rec for key, rec in all_records.items()
        if not rec.get("plan_id") and bool((rec.get("lot") or {}).get("quick_so_dispatch"))
    }


def _next_quick_do_number(db_path: str) -> int:
    """Return a monotonic QDO display number, including restored Quick DO history.

    Restoring a Quick DO releases its batches but must not make a later, different
    Quick DO reuse the same visible QDO number.
    """
    records = _load_created_orders(db_path, include_restored=True)
    numbers = [
        _display_id_number(rec.get("display_do_id") or (rec.get("lot") or {}).get("delivery_order_id"))
        for rec in records.values()
        if not rec.get("plan_id") and bool((rec.get("lot") or {}).get("quick_so_dispatch"))
    ]
    return max(numbers or [0]) + 1


def _load_legacy_created_orders(db_path: str) -> Dict[str, Any]:
    """Keep true pre-plan Created DO history visible, excluding Quick SO records."""
    all_records = _load_created_orders(db_path)
    return {
        key: rec for key, rec in all_records.items()
        if not rec.get("plan_id") and not bool((rec.get("lot") or {}).get("quick_so_dispatch"))
    }


def _active_created_batch_ids(db_path: str) -> set[str]:
    """Batch labels still actively reserved by Created DOs.

    This legacy helper now respects explicit batch-level releases while retaining its
    historical raw-Batch return shape for any external caller.
    """
    records = _load_created_orders(db_path, include_restored=False)
    states = _created_batch_state_map(db_path)
    out: set[str] = set()
    for do_key, rec in records.items():
        for item in (rec.get("lot") or {}).get("items") or []:
            ident = dispatch_core.quick_material_identity(item).upper()
            state = _clean((states.get((_clean(do_key), ident)) or {}).get("state")).upper() or "ACTIVE"
            if state == "RELEASED":
                continue
            batch = _clean(item.get("plate_id") or item.get("item_id"))
            if batch:
                out.add(batch.upper())
    return out


def _quick_so_reserved_batch_ids(db_path: str) -> set[str]:
    """Return exact material identities committed to ACTIVE Created-DO batch reservations.

    The live Google Sheet remains the physical-yard authority. Frozen/Suggested history
    does not reserve material. A whole-DO restore still releases every batch by excluding
    the Created DO, while an explicit batch-level RELEASED state releases only that exact
    material identity from its original Created DO.
    """
    out: set[str] = set()
    states = _created_batch_state_map(db_path)

    for do_key, rec in _load_created_orders(db_path, include_restored=False).items():
        for item in (rec.get("lot") or {}).get("items") or []:
            ident = dispatch_core.quick_material_identity(item)
            if not ident:
                continue
            ident_upper = ident.upper()
            state_row = states.get((_clean(do_key), ident_upper)) or {}
            state = _clean(state_row.get("state")).upper() or "ACTIVE"
            if state == "RELEASED":
                continue
            out.add("I:" + ident_upper)

    return out


def _active_created_reservation_rows(db_path: str, *, so_no: str = "") -> List[Dict[str, Any]]:
    """Flatten active Created DOs into exact, non-released batch reservations."""
    wanted_so = dispatch_core._norm_so_no(so_no)
    states = _created_batch_state_map(db_path)
    rows: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()

    for do_key, rec in _load_created_orders(db_path, include_restored=False).items():
        lot = rec.get("lot") or {}
        for item in lot.get("items") or []:
            item_so = dispatch_core._norm_so_no(item.get("SO_No") or item.get("so_no"))
            if wanted_so and item_so != wanted_so:
                continue
            ident = dispatch_core.quick_material_identity(item).upper()
            if not ident:
                continue
            pair = (_clean(do_key), ident)
            if pair in seen:
                continue
            seen.add(pair)
            state_row = states.get(pair) or {}
            state = _clean(state_row.get("state")).upper() or "ACTIVE"
            if state == "RELEASED":
                continue
            rows.append({
                "do_key": _clean(do_key),
                "material_identity": ident,
                "batch_id": _clean(item.get("plate_id") or item.get("item_id")),
                "so_no": item_so,
                "so_item": dispatch_core._norm_so_item(item.get("SO_ITEM") or item.get("so_item")),
                "original_weight": round(max(0.0, _as_float(item.get("weight"))), 3),
                "original_bin": _norm_bin(item.get("bin")),
                "state": state,
                "display_do_id": _clean(rec.get("display_do_id") or lot.get("delivery_order_id") or lot.get("display_do_id") or lot.get("load_id")),
                "vehicle_number": _clean(rec.get("vehicle_number") or lot.get("vehicle_number")),
                "created_at": rec.get("created_at"),
                "plan_id": int(rec.get("plan_id") or 0) or None,
            })
    return rows


def _live_quick_rows_by_identity() -> Dict[str, List[Dict[str, Any]]]:
    """Return raw live Google rows, including 601/641, keyed by exact material identity."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for index, raw in enumerate(dispatch_core._fetch_google_sheet_rows()):
        probe = dispatch_core._row_to_quick_probe(raw, index)
        ident = dispatch_core.quick_material_identity(probe).upper()
        if ident:
            out.setdefault(ident, []).append(probe)
    return out


def _reserved_batch_release_payload(db_path: str, *, so_no: str = "") -> Dict[str, Any]:
    """Describe active reserved batches and whether each can be manually released now."""
    wanted_so = dispatch_core._norm_so_no(so_no)
    reservations = _active_created_reservation_rows(db_path, so_no=wanted_so)
    live_by_ident = _live_quick_rows_by_identity()
    result: List[Dict[str, Any]] = []

    for row in reservations:
        candidates = live_by_ident.get(_clean(row.get("material_identity")).upper()) or []
        chosen: Optional[Dict[str, Any]] = None
        classification: Dict[str, Any] = {}
        # If an identical source row is duplicated, an actually dispatchable live copy wins.
        for probe in candidates:
            cls = dispatch_core._quick_material_classification(probe, reserved_material_ids=set())
            if chosen is None:
                chosen, classification = probe, cls
            if cls.get("eligible"):
                chosen, classification = probe, cls
                break

        live_found = chosen is not None
        if not live_found:
            classification = {
                "eligible": False,
                "code": "NOT_IN_LIVE_YARD",
                "reason": "Exact reserved material row is not present in the live Google Sheet.",
            }
            chosen = {}

        release_eligible = bool(classification.get("eligible"))
        result.append({
            **row,
            "live_found": live_found,
            "release_eligible": release_eligible,
            "live_code": _clean(classification.get("code")) or ("AVAILABLE" if release_eligible else "LOCKED"),
            "live_reason": _clean(classification.get("reason")),
            "live_status": _clean(chosen.get("status") or chosen.get("Status")),
            "live_bin": _norm_bin(chosen.get("bin") or chosen.get("Batch Storage Bin")),
            "live_weight": round(max(0.0, _as_float(chosen.get("weight") if chosen.get("weight") is not None else chosen.get("Qty"))), 3),
            "mvt": _clean(chosen.get("MVT")),
        })

    # Operational display order: batches that can actually be released now must
    # always appear first. Locked rows remain visible underneath for audit/explanation.
    result.sort(key=lambda x: (
        0 if x.get("release_eligible") else 1,
        dispatch_core._norm_so_item(x.get("so_item")),
        _norm_bin(x.get("live_bin") or x.get("original_bin")),
        _clean(x.get("batch_id")),
        _clean(x.get("display_do_id")),
    ))
    reserved_weight = round(sum(max(0.0, _as_float(x.get("original_weight"))) for x in result), 3)
    releasable = [x for x in result if x.get("release_eligible")]
    releasable_weight = round(sum(max(0.0, _as_float(x.get("live_weight") or x.get("original_weight"))) for x in releasable), 3)
    return {
        "ok": True,
        "version": DISPATCH_PAGE_VERSION,
        "so_no": wanted_so,
        "rows": result,
        "summary": {
            "reserved_batches": len(result),
            "reserved_weight_t": reserved_weight,
            "releasable_batches": len(releasable),
            "releasable_weight_t": releasable_weight,
            "locked_batches": len(result) - len(releasable),
            "locked_weight_t": round(max(0.0, reserved_weight - releasable_weight), 3),
        },
    }


def _release_reserved_batches(
    db_path: str,
    reservations: Any,
    *,
    so_no: str = "",
    release_reason: str = "Manual release from Reserved Batches",
) -> Dict[str, Any]:
    """Atomically release explicitly selected, still-live/non-dispatched reservations."""
    requested: List[Tuple[str, str]] = []
    seen: set[Tuple[str, str]] = set()
    for raw in reservations if isinstance(reservations, list) else []:
        if not isinstance(raw, dict):
            continue
        key = (_clean(raw.get("do_key")), _clean(raw.get("material_identity")).upper())
        if not key[0] or not key[1] or key in seen:
            continue
        seen.add(key)
        requested.append(key)
    if not requested:
        raise ValueError("Select at least one releasable reserved batch.")

    current = _reserved_batch_release_payload(db_path, so_no=so_no)
    current_map = {
        (_clean(row.get("do_key")), _clean(row.get("material_identity")).upper()): row
        for row in current.get("rows") or []
    }
    selected_rows: List[Dict[str, Any]] = []
    blocked: List[str] = []
    for key in requested:
        row = current_map.get(key)
        if not row:
            blocked.append(f"{key[0]} / reservation no longer active")
            continue
        if not row.get("release_eligible"):
            batch = _clean(row.get("batch_id")) or "unknown batch"
            reason = _clean(row.get("live_reason")) or "not releasable from the current live yard data"
            blocked.append(f"{batch}: {reason}")
            continue
        selected_rows.append(row)

    if blocked:
        raise ValueError("Release blocked. " + " | ".join(blocked[:8]))

    now = _now_iso()
    actor = _actor()
    reason = _clean(release_reason)[:500] or "Manual release from Reserved Batches"
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        for row in selected_rows:
            con.execute(
                """
                INSERT INTO dispatch_created_order_batch_state(
                  do_key,material_identity,batch_id,so_no,so_item,original_weight,original_bin,
                  state,released_at,released_by,release_reason,updated_at
                ) VALUES (?,?,?,?,?,?,?,'RELEASED',?,?,?,?)
                ON CONFLICT(do_key,material_identity) DO UPDATE SET
                  batch_id=excluded.batch_id,
                  so_no=excluded.so_no,
                  so_item=excluded.so_item,
                  original_weight=excluded.original_weight,
                  original_bin=excluded.original_bin,
                  state='RELEASED',
                  released_at=excluded.released_at,
                  released_by=excluded.released_by,
                  release_reason=excluded.release_reason,
                  updated_at=excluded.updated_at
                """,
                (
                    row["do_key"], row["material_identity"], row.get("batch_id"), row.get("so_no"), row.get("so_item"),
                    _as_float(row.get("original_weight")), row.get("original_bin"), now, actor, reason, now,
                ),
            )
        con.commit()

    for row in selected_rows:
        _audit(
            db_path, row.get("plan_id"), "RELEASE_RESERVED_BATCH",
            {
                "do_key": row.get("do_key"),
                "display_do_id": row.get("display_do_id"),
                "vehicle_number": row.get("vehicle_number"),
                "material_identity": row.get("material_identity"),
                "batch_id": row.get("batch_id"),
                "so_no": row.get("so_no"),
                "so_item": row.get("so_item"),
                "weight": row.get("live_weight") or row.get("original_weight"),
                "old_bin": row.get("original_bin"),
                "live_bin": row.get("live_bin"),
                "live_status": row.get("live_status"),
                "mvt": row.get("mvt"),
                "released_at": now,
                "release_reason": reason,
            },
        )

    released_weight = round(sum(max(0.0, _as_float(x.get("live_weight") or x.get("original_weight"))) for x in selected_rows), 3)
    refreshed = _reserved_batch_release_payload(db_path, so_no=so_no)
    refreshed["released_count"] = len(selected_rows)
    refreshed["released_weight_t"] = released_weight
    refreshed["released_at"] = now
    return refreshed


def _normalise_vehicle_number(value: Any) -> str:
    raw = _clean(value).upper()
    if not raw:
        raise ValueError("Vehicle Number is required.")
    # Accept spaces/hyphens typed by users but store one canonical form everywhere.
    compact = re.sub(r"[^A-Z0-9]+", "", raw)
    if len(compact) < 6 or len(compact) > 20 or not re.search(r"[A-Z]", compact) or not re.search(r"\d", compact):
        raise ValueError("Enter a valid Vehicle Number, for example CG13AB1234.")
    return compact


def _plan_do_key(plan: Dict[str, Any], lot: Dict[str, Any]) -> str:
    batches = sorted(
        _clean(x.get("plate_id") or x.get("item_id"))
        for x in (lot.get("items") or [])
        if _clean(x.get("plate_id") or x.get("item_id"))
    )
    raw = "|".join([
        str(plan.get("id") or ""), str(plan.get("version") or ""), _clean(plan.get("loading_date")),
        _lot_so_numbers_text(lot), _clean(lot.get("target_bin") or lot.get("loading_bin")),
        f"{_as_float(lot.get('total_weight')):.3f}", ",".join(batches),
    ])
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:28]


def _display_id_number(value: Any) -> int:
    match = re.search(r"(\d+)$", _clean(value))
    return int(match.group(1)) if match else 0


def _persist_reconciliation(db_path: str, plan_id: int, reconciliation: Dict[str, Any]) -> None:
    by_id = {int(x.get("id") or 0): x for x in reconciliation.get("rows") or [] if int(x.get("id") or 0)}
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        for row_id, result in by_id.items():
            detail = dict(result)
            for key in ("id", "plan_id", "source_row", "product", "sold_to_code", "ship_to_code", "sold_to_name", "ship_to_name", "city", "odc", "so_no", "so_item", "planned_weight", "piece_weight", "match_status"):
                detail.pop(key, None)
            con.execute(
                "UPDATE dispatch_plan_rows SET match_status=?,match_detail_json=? WHERE id=? AND plan_id=?",
                (_clean(result.get("match_status")) or "PENDING", json.dumps(detail, ensure_ascii=False, default=str), row_id, int(plan_id)),
            )
        plan_weight = _as_float((reconciliation.get("summary") or {}).get("plan_weight"))
        con.execute(
            "UPDATE dispatch_plans SET plan_weight=?,reconciliation_json=? WHERE id=?",
            (plan_weight, json.dumps(reconciliation, ensure_ascii=False, default=str), int(plan_id)),
        )
        con.commit()


def _store_draft_suggestions(db_path: str, plan: Dict[str, Any], suggested_lots: List[Dict[str, Any]], incomplete_lots: List[Dict[str, Any]]) -> None:
    plan_id = int(plan["id"])
    now = _now_iso()
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        existing_rows = con.execute(
            "SELECT do_key,display_do_id,is_full FROM dispatch_suggested_orders WHERE plan_id=?",
            (plan_id,),
        ).fetchall()
        existing = {str(r["do_key"]): str(r["display_do_id"]) for r in existing_rows}
        max_do = max([_display_id_number(r["display_do_id"]) for r in existing_rows if int(r["is_full"] or 0) == 1] or [0])
        max_il = max([_display_id_number(r["display_do_id"]) for r in existing_rows if int(r["is_full"] or 0) == 0] or [0])
        con.execute("UPDATE dispatch_suggested_orders SET status='STALE_DRAFT',updated_at=? WHERE plan_id=? AND status IN ('SUGGESTED','INCOMPLETE')", (now, plan_id))

        # ``is_full`` is a legacy DB column name. Value 1 now means an active Suggested
        # DO (Truck Load or NTL); value 0 is reserved for true exceptions.
        for is_full, lots in ((1, suggested_lots), (0, incomplete_lots)):
            for lot in lots:
                do_key = _plan_do_key(plan, lot)
                display_id = existing.get(do_key)
                if not display_id:
                    if is_full:
                        max_do += 1
                        display_id = f"DO-{max_do:02d}"
                    else:
                        max_il += 1
                        display_id = f"IL-{max_il:02d}"
                lot["plan_id"] = plan_id
                lot["plan_version"] = int(plan.get("version") or 0)
                lot["loading_date"] = _clean(plan.get("loading_date"))
                lot["do_key"] = do_key
                lot["load_id"] = display_id
                lot["delivery_order_id"] = display_id
                status = "SUGGESTED" if is_full else "INCOMPLETE"
                con.execute(
                    """
                    INSERT INTO dispatch_suggested_orders(plan_id,do_key,display_do_id,snapshot_json,status,is_full,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(plan_id,do_key) DO UPDATE SET
                        display_do_id=excluded.display_do_id,
                        snapshot_json=excluded.snapshot_json,
                        status=excluded.status,
                        is_full=excluded.is_full,
                        updated_at=excluded.updated_at
                    """,
                    (plan_id, do_key, display_id, json.dumps(lot, ensure_ascii=False, separators=(",", ":"), default=str), status, is_full, now, now),
                )
        con.commit()


def _rebuild_draft_plan_uncached(
    app: Any,
    db_path: str,
    plan_id: int,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
    zones_provider: Callable[[], List[dict]],
) -> Dict[str, Any]:
    started = time.perf_counter()
    plan = _load_plan(db_path, plan_id)
    if not plan:
        raise ValueError("Dispatch plan was not found.")
    if plan.get("status") != "DRAFT":
        return _load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=True)

    # SOURCE CHANGE -> EXPENSIVE WORK ONCE -> CACHED RESULT -> MANY FAST READERS.
    # If this exact Draft plan (plan_id + plan_version) has already been
    # reconciled against the current Google source_version, reuse the
    # already-persisted suggestions instead of re-running
    # reconcile_plan_rows / build_dispatch_suggestions_from_items /
    # _enrich_dispatch_payload / attach_lot_plan_trace and re-writing them.
    plan_version = int(plan.get("version") or 0)
    source_version = yard_google_sheets.get_source_version()
    cache_key = (plan_version, source_version)

    with _dispatch_plan_rebuild_lock:
        already_reconciled = _dispatch_plan_rebuild_cache.get(plan_id) == cache_key

    if already_reconciled:
        payload = _load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=False)
        LOG.info("PERF dispatch_rebuild plan_id=%s cache_hit=1 total=%.3fs", plan_id, time.perf_counter() - started)
        return payload

    assigned_bins = dispatch_core._get_dispatch_assigned_bins(get_active_bin_entries)
    inventory_finished = time.perf_counter()
    zones = zones_provider() if zones_provider else []
    rows = _load_plan_rows(db_path, plan_id)
    inputs_finished = time.perf_counter()
    reconciliation = plan_engine.reconcile_plan_rows(rows, assigned_bins)
    reconciled_finished = time.perf_counter()
    # Reference-only same-SO candidate universe: kept out of the persisted reconciliation JSON.
    same_so_available = reconciliation.pop("same_so_available", None) or {}
    authorised = list(reconciliation.get("authorized_items") or [])
    core_payload = dispatch_core.build_dispatch_suggestions_from_items(
        authorised, zones, max_units=max(600, len(authorised) + 10), include_wip_opportunities=False
    )
    suggestions_finished = time.perf_counter()
    enriched = _enrich_dispatch_payload(core_payload, assigned_bins, zones)
    units = list(enriched.get("units") or [])
    plan_engine.attach_lot_plan_trace(units)
    plan_engine.attach_same_so_available(units, same_so_available)
    suggested_lots = [x for x in units if x.get("is_suggested_do")]
    incomplete_lots = [x for x in units if not x.get("is_suggested_do")]

    # Every plan-authorised physical batch in a Suggested DO is traced back to its plan row.
    suggested_by_row: Dict[int, float] = {}
    for lot in suggested_lots:
        for line in lot.get("plan_row_consumption") or []:
            rid = int(line.get("plan_row_id") or 0)
            suggested_by_row[rid] = suggested_by_row.get(rid, 0.0) + _as_float(line.get("weight"))
    for row in reconciliation.get("rows") or []:
        rid = int(row.get("id") or 0)
        allocated = round(suggested_by_row.get(rid, 0.0), 3)
        row["suggested_allocated_weight"] = allocated
        row["residual_eligible_fg_weight"] = round(max(0.0, _as_float(row.get("authorized_fg_weight")) - allocated), 3)
        if _as_float(row.get("authorized_fg_weight")) > 0 and allocated >= _as_float(row.get("authorized_fg_weight")) - 0.01:
            row["allocation_status"] = "PLAN_EXHAUSTED"

    summary = reconciliation.setdefault("summary", {})
    summary["suggested_do_weight"] = round(sum(_as_float(x.get("total_weight")) for x in suggested_lots), 3)
    summary["suggested_do_count"] = len(suggested_lots)
    summary["truck_load_count"] = sum(1 for x in suggested_lots if x.get("is_full_truck_load"))
    summary["ntl_count"] = sum(1 for x in suggested_lots if x.get("is_ntl"))
    summary["incomplete_weight"] = round(sum(_as_float(x.get("total_weight")) for x in incomplete_lots), 3)
    summary["finishing_move_batches"] = sum(int(x.get("move_count") or 0) for x in suggested_lots)
    summary["finishing_move_weight"] = round(sum(_as_float(x.get("move_weight")) for x in suggested_lots), 3)
    physical_authorized = _as_float(summary.get("authorized_batch_weight")) or _as_float(summary.get("eligible_fg_weight"))
    summary["residual_eligible_fg_weight"] = round(max(0.0, physical_authorized - _as_float(summary.get("suggested_do_weight"))), 3)
    summary["wip_opportunity_count"] = len(reconciliation.get("wip_opportunities") or [])

    _persist_reconciliation(db_path, plan_id, reconciliation)
    _store_draft_suggestions(db_path, plan, suggested_lots, incomplete_lots)
    _audit(db_path, plan_id, "PLAN_RECONCILED", {"summary": summary})
    _audit(db_path, plan_id, "SUGGESTIONS_GENERATED", {"count": len(suggested_lots), "weight": summary["suggested_do_weight"]})
    persisted_finished = time.perf_counter()

    # Publish success only now: build-then-publish keeps a failed rebuild
    # from ever being mistaken for a completed one, so a transient error
    # here simply means the next request retries the full rebuild rather
    # than silently serving a stale/incomplete plan.
    with _dispatch_plan_rebuild_lock:
        _dispatch_plan_rebuild_cache[plan_id] = cache_key

    payload = _load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=False)
    LOG.info(
        "PERF dispatch_rebuild plan_id=%s cache_hit=0 inventory=%.3fs inputs=%.3fs reconcile=%.3fs suggestions=%.3fs persist=%.3fs payload=%.3fs total=%.3fs",
        plan_id, inventory_finished - started, inputs_finished - inventory_finished,
        reconciled_finished - inputs_finished, suggestions_finished - reconciled_finished,
        persisted_finished - suggestions_finished, time.perf_counter() - persisted_finished,
        time.perf_counter() - started,
    )
    return payload


def _rebuild_draft_plan(
    app: Any,
    db_path: str,
    plan_id: int,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
    zones_provider: Callable[[], List[dict]],
) -> Dict[str, Any]:
    # Single-flight the expensive reconciliation for a Draft plan. The inner
    # function double-checks its (plan_version, source_version) cache after
    # this lock is acquired, so concurrent first readers do not all rebuild.
    with _dispatch_plan_rebuild_lock:
        return _rebuild_draft_plan_uncached(
            app, db_path, plan_id, get_active_bin_entries, zones_provider
        )


def _live_status_warnings(
    suggestions: List[Dict[str, Any]],
    assigned_bins: Dict[str, List[dict]],
) -> Dict[str, List[str]]:
    current: Dict[str, Dict[str, Any]] = {}
    for items in (assigned_bins or {}).values():
        for item in items or []:
            bid = _clean(item.get("plate_id") or item.get("item_id"))
            if bid:
                current[bid] = item
    warnings: Dict[str, List[str]] = {}
    for rec in suggestions:
        if not int(rec.get("is_full") or 0):
            continue
        lot = rec.get("lot") or {}
        issues = []
        for old in lot.get("items") or []:
            bid = _clean(old.get("plate_id") or old.get("item_id"))
            now = current.get(bid)
            if not now:
                issues.append(f"Batch {bid or 'unknown'} is no longer present in the live yard feed.")
                continue
            eligibility_probe = dict(now)
            # Preserve dated-plan trace markers when checking a frozen batch against
            # today's live row. Live Google Sheet FG is still mandatory; these markers
            # never bypass the live Status=FG eligibility rule.
            if old.get("plan_authorized") or old.get("plan_row_id") or old.get("plan_source_row"):
                eligibility_probe["plan_authorized"] = True
                eligibility_probe["plan_row_id"] = old.get("plan_row_id") or -1
                eligibility_probe["plan_source_row"] = old.get("plan_source_row") or -1
                eligibility_probe["explicit_plan_batch"] = bool(old.get("explicit_plan_batch"))
                eligibility_probe["plan_format"] = _clean(old.get("plan_format"))
            if not dispatch_core._eligible(eligibility_probe):
                issues.append(f"Batch {bid} is no longer dispatch-ready in the live data.")
            old_bin = _norm_bin(old.get("bin"))
            new_bin = _norm_bin(now.get("bin"))
            if old_bin and new_bin and old_bin != new_bin:
                issues.append(f"Batch {bid} moved from {old_bin} to {new_bin} after the plan was frozen.")
        if issues:
            warnings[str(rec.get("do_key"))] = issues[:12]
    return warnings


def _load_plan_payload(
    app: Any,
    db_path: str,
    plan_id: int,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
    zones_provider: Callable[[], List[dict]],
    *,
    check_live: bool = True,
) -> Dict[str, Any]:
    plan = _load_plan(db_path, plan_id)
    if not plan:
        raise ValueError("Dispatch plan was not found.")
    rows = _load_plan_rows(db_path, plan_id)
    suggestions = _load_suggestions(db_path, plan_id)
    created = _load_created_orders(db_path, plan_id=plan_id)
    notification = _load_notification(db_path, plan_id)

    live_warnings: Dict[str, List[str]] = {}
    if check_live and plan.get("status") in {"FROZEN", "SUPERSEDED"}:
        try:
            assigned_bins = dispatch_core._get_dispatch_assigned_bins(get_active_bin_entries)
            live_warnings = _live_status_warnings(suggestions, assigned_bins)
        except Exception as exc:
            app.logger.warning("Frozen Dispatch live-warning check failed for plan %s: %s", plan_id, exc)

    full = []
    incomplete = []
    for rec in suggestions:
        lot = rec.get("lot") or {}
        lot["server_status"] = rec.get("status")
        lot["display_do_id"] = rec.get("display_do_id")
        lot["live_status_warnings"] = live_warnings.get(str(rec.get("do_key")), [])
        if int(rec.get("is_full") or 0):
            full.append(lot)
        else:
            incomplete.append(lot)

    rec = plan.get("reconciliation") if isinstance(plan.get("reconciliation"), dict) else {}
    summary = dict((rec or {}).get("summary") or {})
    created_count = len(created)
    pending = sum(1 for x in full if str(x.get("server_status")) not in {"CREATED"})
    summary.update({
        "created_do_count": created_count,
        "pending_do_count": pending,
        "suggested_do_count": len(full),
        "suggested_do_weight": round(sum(_as_float(x.get("total_weight")) for x in full), 3),
    })
    return {
        "ok": True,
        "version": DISPATCH_PAGE_VERSION,
        "plan": {k: v for k, v in plan.items() if k not in {"reconciliation"}},
        "summary": summary,
        "reconciliation": {"rows": rows, "summary": summary},
        "suggestions": full,
        "incomplete": incomplete,
        "wip_opportunities": [],
        "created": created,
        "legacy_created": _load_legacy_created_orders(db_path),
        "notification": notification,
        "history": _list_plans(db_path),
        "comparison": plan.get("comparison") or {},
        "live_warning_count": sum(len(x) for x in live_warnings.values()),
    }


def _default_plan_id(db_path: str, requested_date: str = "") -> Optional[int]:
    _ensure_dispatch_schema(db_path)
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        if requested_date:
            row = con.execute(
                "SELECT id FROM dispatch_plans WHERE loading_date=? ORDER BY CASE WHEN status IN ('DRAFT','FROZEN') THEN 0 ELSE 1 END,version DESC LIMIT 1",
                (requested_date,),
            ).fetchone()
            return int(row[0]) if row else None
        today = _now_ist().date()
        tomorrow = (today + timedelta(days=1)).isoformat()
        row = con.execute("SELECT id FROM dispatch_plans WHERE loading_date=? AND status IN ('DRAFT','FROZEN') ORDER BY version DESC LIMIT 1", (tomorrow,)).fetchone()
        if row:
            return int(row[0])
        row = con.execute(
            "SELECT id FROM dispatch_plans WHERE loading_date>=? AND status IN ('DRAFT','FROZEN') ORDER BY loading_date ASC,version DESC LIMIT 1",
            (today.isoformat(),),
        ).fetchone()
        if row:
            return int(row[0])
        row = con.execute("SELECT id FROM dispatch_plans ORDER BY loading_date DESC,version DESC LIMIT 1").fetchone()
        return int(row[0]) if row else None


def _safe_upload_name(filename: str) -> str:
    name = os.path.basename(_clean(filename))
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")
    return name[:180] or "dispatch_plan.csv"


def _insert_plan(
    db_path: str,
    *,
    loading_date: str,
    parsed: Dict[str, Any],
    original_filename: str,
    stored_filename: str,
) -> int:
    file_hash = _clean(parsed.get("file_hash"))
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        dup = con.execute("SELECT id,version FROM dispatch_plans WHERE loading_date=? AND file_hash=? ORDER BY version DESC LIMIT 1", (loading_date, file_hash)).fetchone()
        if dup:
            raise FileExistsError(f"This exact plan has already been uploaded for {loading_date} as Version {dup['version']}.")
        prev = con.execute("SELECT id,version FROM dispatch_plans WHERE loading_date=? ORDER BY version DESC LIMIT 1", (loading_date,)).fetchone()
        version = int(prev["version"] or 0) + 1 if prev else 1
        previous_rows: List[Dict[str, Any]] = []
        if prev:
            old = con.execute("SELECT * FROM dispatch_plan_rows WHERE plan_id=? ORDER BY source_row", (int(prev["id"]),)).fetchall()
            previous_rows = [dict(x) for x in old]
        comparison = plan_engine.compare_plan_rows(previous_rows, parsed.get("rows") or []) if prev else {"added": [], "removed": [], "quantity_changed": [], "commercial_changed": []}
        now = _now_iso()
        con.execute(
            "UPDATE dispatch_plans SET status='SUPERSEDED',superseded_at=? WHERE loading_date=? AND status IN ('DRAFT','FROZEN')",
            (now, loading_date),
        )
        cur = con.execute(
            """
            INSERT INTO dispatch_plans(loading_date,version,status,uploaded_at,uploaded_by,original_filename,stored_filename,file_hash,file_stats_json,plan_weight,comparison_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                loading_date, version, "DRAFT", now, _actor(), original_filename, stored_filename, file_hash,
                json.dumps(parsed.get("stats") or {}, ensure_ascii=False, default=str),
                round(sum(_as_float(x.get("planned_weight")) for x in parsed.get("rows") or []), 3),
                json.dumps(comparison, ensure_ascii=False, default=str),
            ),
        )
        plan_id = int(cur.lastrowid)
        for row in parsed.get("rows") or []:
            initial_detail = {
                key: row.get(key)
                for key in ("plan_format", "explicit_batch_ids")
                if row.get(key)
            }
            con.execute(
                """
                INSERT INTO dispatch_plan_rows(plan_id,source_row,product,sold_to_code,ship_to_code,sold_to_name,ship_to_name,city,odc,so_no,so_item,planned_weight,piece_weight,match_status,match_detail_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?)
                """,
                (
                    plan_id, int(row.get("source_row") or 0), _clean(row.get("product")), _clean(row.get("sold_to_code")),
                    _clean(row.get("ship_to_code")), _clean(row.get("sold_to_name")), _clean(row.get("ship_to_name")),
                    _clean(row.get("city")), _clean(row.get("odc")), _clean(row.get("so_no")), _clean(row.get("so_item")),
                    _as_float(row.get("planned_weight")), _as_float(row.get("piece_weight")),
                    json.dumps(initial_detail, ensure_ascii=False, separators=(",", ":"), default=str),
                ),
            )
        con.commit()
    _audit(db_path, plan_id, "PLAN_UPLOADED", {"loading_date": loading_date, "version": version, "filename": original_filename})
    if prev:
        _audit(db_path, plan_id, "PLAN_REVISED", {"previous_plan_id": int(prev["id"]), "previous_version": int(prev["version"]), "comparison": comparison})
    return plan_id

# -----------------------------------------------------------------------------
# PDFs and the existing private WhatsApp alert gateway
# -----------------------------------------------------------------------------

def _pdf_helpers():
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, PageBreak
    except ImportError as exc:
        raise RuntimeError("ReportLab is required for Dispatch PDF attachments.") from exc
    return colors, TA_CENTER, A4, landscape, ParagraphStyle, getSampleStyleSheet, mm, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, PageBreak


def _format_so_items(lot: Dict[str, Any]) -> str:
    rows = lot.get("so_item_weights") or []
    return "; ".join(
        f"{_clean(row.get('so_no')) or '-'} / Item {_clean(row.get('so_item')) or '-'} - {_as_float(row.get('weight')):.2f} T"
        for row in rows
    ) or "-"


def _finishing_summary(lot: Dict[str, Any]) -> str:
    moves = lot.get("finishing_moves") or lot.get("move_suggestions") or []
    if not moves:
        return "No movement required - One-Bin Ready"
    return f"{len(moves)} batch move{'s' if len(moves) != 1 else ''} / {sum(_as_float(m.get('weight')) for m in moves):.2f} T to {_clean(lot.get('target_bin')) or 'target bin'}"


def _dispatch_load_text(lot: Dict[str, Any]) -> str:
    weight = _as_float(lot.get("total_weight"))
    topup = " - ODC + Short-Material Top-up" if lot.get("odc_short_topup_used") else ""
    if lot.get("is_ntl") or _clean(lot.get("load_type")).upper() == "NTL":
        return f"{weight:.2f} T - NTL (Non-Truck Load){topup}"
    requested = _as_float(lot.get("requested_truck_capacity_t"))
    if requested > 0.0 and (lot.get("user_selected_dispatch") or _clean(lot.get("lot_kind")).upper() == "USER_SELECTED"):
        return f"{weight:.2f} T - Requested {requested:.2f} T Truck{topup}"
    nominal = float(lot.get("truck_class_tons") or lot.get("target_tons") or dispatch_core.truck_class_for_weight(weight) or 0.0)
    if lot.get("is_full_truck_load") or nominal > 0.0:
        return f"{weight:.2f} T - {int(nominal)} T Truck" if nominal > 0.0 else f"{weight:.2f} T - Truck Load"
    return f"{weight:.2f} T"


def _jindal_logo_path(app: Any) -> str:
    root = _clean(getattr(app, "root_path", "")) or os.path.dirname(__file__)
    return os.path.join(root, "static", "jindal-logo.png")


def _draw_pdf_brand_header(canvas: Any, app: Any, *, page_size: Tuple[float, float], title: str, right_text: str, navy: Any, orange: Any, white: Any, mm: float) -> None:
    width, height = page_size
    canvas.saveState()
    canvas.setFillColor(navy); canvas.rect(0, height-15*mm, width, 15*mm, fill=1, stroke=0)
    canvas.setFillColor(orange); canvas.rect(0, height-15*mm, width, 1.4*mm, fill=1, stroke=0)
    x = 9*mm
    logo_path = _jindal_logo_path(app)
    if os.path.isfile(logo_path):
        try:
            canvas.drawImage(logo_path, x, height-12.2*mm, width=26*mm, height=8.2*mm, preserveAspectRatio=True, mask='auto', anchor='sw')
            x += 30*mm
        except Exception:
            pass
    canvas.setFillColor(white); canvas.setFont("Helvetica-Bold", 10.5)
    canvas.drawString(x, height-9*mm, title)
    canvas.setFont("Helvetica", 7)
    canvas.drawRightString(width-9*mm, height-9*mm, right_text)
    canvas.restoreState()


def _generate_preparation_pdf(app: Any, plan: Dict[str, Any], suggestions: List[Dict[str, Any]], summary: Dict[str, Any]) -> str:
    colors, TA_CENTER, A4, landscape, ParagraphStyle, getSampleStyleSheet, mm, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, PageBreak = _pdf_helpers()
    filename = f"dispatch_plan_{int(plan['id'])}_v{int(plan['version'])}_preparation.pdf"
    path = os.path.join(_attachment_dir(app), filename)
    page_size = landscape(A4)
    NAVY = colors.HexColor("#17365D"); BLUE = colors.HexColor("#2F5597"); ORANGE = colors.HexColor("#ED7D31")
    GREEN = colors.HexColor("#1F7A5A"); GRID = colors.HexColor("#D6DEE8"); LIGHT = colors.HexColor("#F6F8FB")
    TEXT = colors.HexColor("#1F2937"); MUTED = colors.HexColor("#667085"); RED = colors.HexColor("#B42318")
    doc = SimpleDocTemplate(path, pagesize=page_size, leftMargin=9*mm, rightMargin=9*mm, topMargin=21*mm, bottomMargin=11*mm,
                            title=f"Daily Dispatch Preparation Plan {plan['loading_date']} V{plan['version']}", author="Jindal Steel Yard Manager")
    styles = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=styles["BodyText"], fontName="Helvetica", fontSize=6.8, leading=8.2, textColor=TEXT)
    bold = ParagraphStyle("bold", parent=body, fontName="Helvetica-Bold")
    small = ParagraphStyle("small", parent=body, fontSize=6.1, leading=7.2, textColor=MUTED)
    table_text = ParagraphStyle("table", parent=body, fontSize=5.7, leading=6.8)
    center = ParagraphStyle("center", parent=table_text, alignment=TA_CENTER)
    section = ParagraphStyle("section", parent=bold, fontSize=9.2, leading=10.5, textColor=NAVY)
    warn = ParagraphStyle("warn", parent=body, fontName="Helvetica-Bold", fontSize=6.4, leading=7.5, textColor=RED)

    def P(value: Any, style=body):
        text = _clean(value) or "-"
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return Paragraph(text, style)

    def header(canvas, _doc):
        width, _height = page_size
        _draw_pdf_brand_header(
            canvas, app, page_size=page_size, title="DAILY DISPATCH PREPARATION PLAN",
            right_text=f"Loading Date: {plan['loading_date']}  |  Version: {plan['version']}",
            navy=NAVY, orange=ORANGE, white=colors.white, mm=mm,
        )
        canvas.saveState(); canvas.setFillColor(MUTED); canvas.setFont("Helvetica", 6.2)
        canvas.drawString(9*mm, 5*mm, "Suggested/planned DOs for the loading date - not yet created at preparation stage")
        canvas.drawRightString(width-9*mm, 5*mm, f"Page {canvas.getPageNumber()}"); canvas.restoreState()

    story: List[Any] = []
    story.append(P("DAILY DISPATCH PREPARATION PLAN", ParagraphStyle("title", parent=bold, fontSize=14, leading=16, textColor=NAVY)))
    story.append(P(f"Loading Date: {plan['loading_date']}   |   Plan Version: {plan['version']}   |   Generated: {_now_ist().strftime('%d-%m-%Y %H:%M')}", small))
    story.append(P("These are Suggested / Planned DOs for the loading date. They are NOT created Delivery Orders yet. Finishing should prepare, consolidate and move the listed batches before loading.", warn))
    story.append(Spacer(1, 3*mm))
    summary_rows = [
        ["Plan FG Weight", f"{_as_float(summary.get('plan_weight')):.2f} T", "Suggested DOs", str(int(summary.get('suggested_do_count') or len(suggestions))), "Suggested Weight", f"{_as_float(summary.get('suggested_do_weight')):.2f} T"],
        ["Truck Loads", str(int(summary.get('truck_load_count') or 0)), "NTL", str(int(summary.get('ntl_count') or 0)), "Move Batches", str(int(summary.get('finishing_move_batches') or 0))],
    ]
    st = Table([[P(x, bold if i%2==0 else body) for i,x in enumerate(r)] for r in summary_rows], colWidths=[31*mm,30*mm,31*mm,30*mm,31*mm,30*mm])
    st.setStyle(TableStyle([("BOX",(0,0),(-1,-1),0.5,GRID),("INNERGRID",(0,0),(-1,-1),0.25,GRID),("BACKGROUND",(0,0),(-1,-1),LIGHT),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("PADDING",(0,0),(-1,-1),5)]))
    story.append(st); story.append(Spacer(1, 4*mm))

    for idx, lot in enumerate(suggestions):
        if idx:
            story.append(Spacer(1, 3*mm))
        do_id = _clean(lot.get("delivery_order_id") or lot.get("display_do_id") or lot.get("load_id")) or f"DO-{idx+1:02d}"
        load_tag = "NTL" if lot.get("is_ntl") else "TRUCK"
        priority_text = _lot_priority_text(lot)
        priority_tag = f" | {priority_text}" if priority_text and priority_text != load_tag else ""
        story.append(P(f"{do_id}{priority_tag} | {load_tag} | {_clean(lot.get('sold_to_party_name') or lot.get('customer'))} | {_as_float(lot.get('total_weight')):.2f} T", section))
        meta = [
            ["Ship-to / City", f"{_clean(lot.get('ship_to_party_name'))} - {_clean(lot.get('ship_to_party_city') or lot.get('city'))}", "SO / Items", _format_so_items(lot)],
            ["Load Type", _dispatch_load_text(lot), "Target / LP", f"{_clean(lot.get('target_bin'))} -> {_clean(lot.get('suggested_loading_point'))}"],
            ["Finishing", _finishing_summary(lot), "Move Weight", f"{_as_float(lot.get('move_weight')):.2f} T"],
        ]
        fallback_rows = lot.get("plan_fallback_mappings") or []
        if fallback_rows:
            fallback_text = "; ".join(
                f"Plan row SO {_clean(x.get('requested_so_no')) or '-'} / Item {_clean(x.get('requested_so_item')) or '-'} -> batch(es) from Item {_clean(x.get('used_so_item')) or '-'} of the same SO {_clean(x.get('used_so_no')) or '-'}"
                for x in fallback_rows
            )
            meta.append(["SO / Item Trace", fallback_text, "Trace", "Same SO No; SO Item is traceability only and is not a material-selection boundary."])
        mt = Table([[P(c, small if col%2==0 else body) for col,c in enumerate(r)] for r in meta], colWidths=[25*mm,92*mm,24*mm,122*mm])
        mt.setStyle(TableStyle([("BOX",(0,0),(-1,-1),0.45,GRID),("INNERGRID",(0,0),(-1,-1),0.22,GRID),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("LEFTPADDING",(0,0),(-1,-1),4),("RIGHTPADDING",(0,0),(-1,-1),4),("TOPPADDING",(0,0),(-1,-1),3),("BOTTOMPADDING",(0,0),(-1,-1),3)]))
        story.append(mt); story.append(Spacer(1, 2*mm))
        headers = ["Batch","SO / Item","Wt T","Current Bin","Target Bin","Action","Stack","Dimensions","Status"]
        data = [[P(h, ParagraphStyle("hdr", parent=center, fontName="Helvetica-Bold", textColor=colors.white, fontSize=5.5, leading=6.4)) for h in headers]]
        for item in lot.get("items") or []:
            action = _clean(item.get("handling_action")) or "KEEP"
            current_bin = _clean(item.get("bin")) or "-"
            target = _clean(item.get("target_loading_bin") or lot.get("target_bin")) or "-"
            dims = f"T {_clean(item.get('thickness')) or '-'} / W {_clean(item.get('width')) or '-'} / L {_clean(item.get('length')) or '-'} / Pcs {_clean(item.get('pieces')) or '-'}"
            status = f"Status: {_clean(item.get('status')) or '-'} | FI: {_clean(item.get('FI_Rel_text')) or '-'} | Pay: {_clean(item.get('Payment_Status') or item.get('payment_status')) or '-'}"
            data.append([
                P(_clean(item.get("plate_id") or item.get("item_id")), table_text),
                P(f"{_clean(item.get('SO_No') or item.get('so_no'))} / {_clean(item.get('SO_ITEM') or item.get('so_item'))}", table_text),
                P(f"{_as_float(item.get('weight')):.2f}", center), P(current_bin, center), P(target, center),
                P(action, table_text), P(f"Top {_clean(item.get('from_top')) or '-'} / Bottom {_clean(item.get('from_bottom')) or '-'}", center),
                P(dims, table_text), P(status, table_text),
            ])
        bt = Table(data, repeatRows=1, colWidths=[25*mm,31*mm,12*mm,20*mm,20*mm,19*mm,25*mm,48*mm,63*mm])
        cmds = [("BACKGROUND",(0,0),(-1,0),BLUE),("BOX",(0,0),(-1,-1),0.45,GRID),("INNERGRID",(0,0),(-1,-1),0.2,GRID),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3),("TOPPADDING",(0,0),(-1,-1),3),("BOTTOMPADDING",(0,0),(-1,-1),3)]
        for r in range(1, len(data)):
            if r % 2 == 0: cmds.append(("BACKGROUND",(0,r),(-1,r),LIGHT))
            action_text = _clean((lot.get("items") or [])[r-1].get("handling_action")).upper()
            if action_text == "KEEP": cmds.append(("TEXTCOLOR",(5,r),(5,r),GREEN))
        bt.setStyle(TableStyle(cmds)); story.append(bt)

    doc.build(story, onFirstPage=header, onLaterPages=header)
    return filename


def _generate_preparation_excel(app: Any, plan: Dict[str, Any], suggestions: List[Dict[str, Any]], summary: Dict[str, Any]) -> str:
    """Create a clear Finishing working workbook beside the preparation PDF.

    The workbook is intentionally operational rather than decorative: frozen panes,
    filters, wrapped text, sensible widths and separate sheets keep long batch lists
    readable without cell overlap.
    """
    try:
        from openpyxl import Workbook
        from openpyxl.drawing.image import Image as XLImage
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise RuntimeError("openpyxl is required for the Dispatch preparation Excel attachment.") from exc

    filename = f"dispatch_plan_{int(plan['id'])}_v{int(plan['version'])}_preparation.xlsx"
    path = os.path.join(_attachment_dir(app), filename)

    navy = "17365D"
    blue = "2F5597"
    orange = "ED7D31"
    light = "F4F7FB"
    pale_blue = "EAF1FB"
    pale_orange = "FCEAD9"
    pale_red = "FDE9E7"
    green = "1F7A5A"
    white = "FFFFFF"
    text = "1F2937"
    muted = "667085"
    grid = "D6DEE8"

    thin = Side(style="thin", color=grid)
    border = Border(bottom=thin)
    header_fill = PatternFill("solid", fgColor=navy)
    sub_fill = PatternFill("solid", fgColor=blue)
    light_fill = PatternFill("solid", fgColor=light)
    caution_fill = PatternFill("solid", fgColor=pale_orange)
    issue_fill = PatternFill("solid", fgColor=pale_red)
    link_fill = PatternFill("solid", fgColor=pale_blue)

    wb = Workbook()
    wb.remove(wb.active)

    def _safe_text(value: Any) -> str:
        return _clean(value) or "-"

    def _apply_header(ws: Any, row: int, columns: int, *, fill: Any = header_fill) -> None:
        for col in range(1, columns + 1):
            cell = ws.cell(row=row, column=col)
            cell.fill = fill
            cell.font = Font(name="Arial", size=9, bold=True, color=white)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[row].height = 26

    def _format_body(ws: Any, start_row: int, end_row: int, columns: int) -> None:
        for row in ws.iter_rows(min_row=start_row, max_row=max(start_row, end_row), min_col=1, max_col=columns):
            for cell in row:
                cell.font = Font(name="Arial", size=9, color=text)
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                cell.border = border

    def _set_widths(ws: Any, widths: List[float]) -> None:
        for idx, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(idx)].width = width

    def _title(ws: Any, title: str, subtitle: str, last_col: int) -> int:
        ws.sheet_view.showGridLines = False
        ws.row_dimensions[1].height = 31
        ws.row_dimensions[2].height = 22
        logo_path = _jindal_logo_path(app)
        title_start = 4
        if os.path.isfile(logo_path):
            try:
                logo = XLImage(logo_path)
                logo.width = 118
                logo.height = 36
                ws.add_image(logo, "A1")
            except Exception:
                title_start = 1
        else:
            title_start = 1
        ws.merge_cells(start_row=1, start_column=title_start, end_row=1, end_column=last_col)
        cell = ws.cell(1, title_start, title)
        cell.fill = header_fill
        cell.font = Font(name="Arial", size=15, bold=True, color=white)
        cell.alignment = Alignment(horizontal="left", vertical="center")
        ws.merge_cells(start_row=2, start_column=title_start, end_row=2, end_column=last_col)
        cell2 = ws.cell(2, title_start, subtitle)
        cell2.fill = PatternFill("solid", fgColor=orange)
        cell2.font = Font(name="Arial", size=9, bold=True, color=white)
        cell2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        return 4

    # ------------------------------------------------------------------ Summary
    ws = wb.create_sheet("Summary")
    start = _title(
        ws,
        "DAILY DISPATCH PREPARATION - DO SUGGESTED",
        f"Loading Date: {_safe_text(plan.get('loading_date'))}  |  Plan Version: {int(plan.get('version') or 0)}  |  NOT CREATED YET",
        8,
    )
    ws["A4"] = "Purpose"
    ws["B4"] = "Finishing working plan for Suggested DOs. These DOs are planned for the loading date and are not Created DOs yet."
    ws.merge_cells("B4:H4")
    ws["A4"].font = Font(name="Arial", size=9, bold=True, color=navy)
    ws["B4"].font = Font(name="Arial", size=9, bold=True, color=text)
    ws["B4"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[4].height = 34

    kpis = [
        ("Plan FG Weight", f"{_as_float(summary.get('plan_weight')):.2f} T"),
        ("Suggested DOs", str(int(summary.get('suggested_do_count') or len(suggestions)))),
        ("Suggested Weight", f"{_as_float(summary.get('suggested_do_weight')):.2f} T"),
        ("Truck Loads", str(int(summary.get('truck_load_count') or 0))),
        ("NTL", str(int(summary.get('ntl_count') or 0))),
        ("Move Batches", str(int(summary.get('finishing_move_batches') or 0))),
        ("Move Weight", f"{_as_float(summary.get('finishing_move_weight')):.2f} T"),
    ]
    ws.append([])
    ws.append(["KPI", "Value", "KPI", "Value", "KPI", "Value", "KPI", "Value"])
    _apply_header(ws, 6, 8)
    r = 7
    for i in range(0, len(kpis), 4):
        row = []
        for label, value in kpis[i:i+4]:
            row.extend([label, value])
        while len(row) < 8:
            row.extend(["", ""])
        ws.append(row)
        for c in range(1, 9, 2):
            ws.cell(r, c).font = Font(name="Arial", size=8, bold=True, color=muted)
            ws.cell(r, c).fill = light_fill
            ws.cell(r, c + 1).font = Font(name="Arial", size=11, bold=True, color=navy)
            ws.cell(r, c + 1).fill = light_fill
            ws.cell(r, c).alignment = ws.cell(r, c + 1).alignment = Alignment(vertical="center", wrap_text=True)
        ws.row_dimensions[r].height = 28
        r += 1
    _set_widths(ws, [18, 18, 18, 18, 18, 18, 18, 18])
    ws.freeze_panes = "A6"
    ws.print_options.horizontalCentered = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    # ------------------------------------------------------------- Suggested DOs
    ws = wb.create_sheet("Suggested DOs")
    header_row = _title(
        ws,
        "SUGGESTED DOs - FINISHING PREPARATION",
        "Truck Loads and NTL for the selected loading date. These are Suggested DOs, not Created DOs.",
        14,
    )
    columns = [
        "Suggested DO", "Priority", "Load Type", "Load T", "Vehicle Type", "Customer", "City",
        "SO / Items", "Target Bin", "Loading Point", "One-Bin Ready", "Move Batches", "Move Weight T", "Finishing Instruction",
    ]
    ws.append(columns)
    _apply_header(ws, header_row, len(columns))
    for lot in suggestions:
        do_id = _clean(lot.get("delivery_order_id") or lot.get("display_do_id") or lot.get("load_id")) or "DO"
        load_type = "NTL" if lot.get("is_ntl") else "TRUCK"
        ws.append([
            do_id,
            _lot_priority_label(lot),
            load_type,
            round(_as_float(lot.get("total_weight")), 3),
            _clean(lot.get("vehicle_type")) or "-",
            _clean(lot.get("sold_to_party_name") or lot.get("customer")) or "-",
            _clean(lot.get("ship_to_party_city") or lot.get("city")) or "-",
            _format_so_items(lot),
            _clean(lot.get("target_bin")) or "-",
            _clean(lot.get("suggested_loading_point")) or "-",
            "YES" if lot.get("single_bin_ready") else "NO",
            int(lot.get("move_count") or 0),
            round(_as_float(lot.get("move_weight")), 3),
            _finishing_summary(lot),
        ])
    last = ws.max_row
    _format_body(ws, header_row + 1, last, len(columns))
    for row in range(header_row + 1, last + 1):
        if ws.cell(row, 3).value == "NTL":
            for col in range(1, len(columns) + 1):
                ws.cell(row, col).fill = caution_fill
        elif ws.cell(row, 11).value == "YES":
            ws.cell(row, 11).font = Font(name="Arial", size=9, bold=True, color=green)
    ws.freeze_panes = f"A{header_row+1}"
    ws.auto_filter.ref = f"A{header_row}:N{last}"
    _set_widths(ws, [14, 10, 10, 10, 12, 28, 18, 48, 15, 15, 14, 13, 14, 42])
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    # ------------------------------------------------------------ Batch Movement
    ws = wb.create_sheet("Batch Movement")
    header_row = _title(
        ws,
        "BATCH MOVEMENT WORKING SHEET",
        "Use this sheet for Finishing preparation. Filter by Suggested DO, Current Bin, Target Bin, Loading Point or Action.",
        21,
    )
    columns = [
        "Suggested DO", "Priority", "Load Type", "Customer", "City", "SO", "SO Item", "Batch",
        "Wt T", "Current Bin", "Target Bin", "Loading Point", "Action", "From Top", "From Bottom",
        "Length", "Width", "Thickness", "Status", "FI Status", "Payment Status",
    ]
    ws.append(columns)
    _apply_header(ws, header_row, len(columns))
    for lot in suggestions:
        do_id = _clean(lot.get("delivery_order_id") or lot.get("display_do_id") or lot.get("load_id")) or "DO"
        priority = _lot_priority_label(lot)
        load_type = "NTL" if lot.get("is_ntl") else "TRUCK"
        for item in lot.get("items") or []:
            ws.append([
                do_id, priority, load_type,
                _clean(lot.get("sold_to_party_name") or lot.get("customer")) or "-",
                _clean(lot.get("ship_to_party_city") or lot.get("city")) or "-",
                _clean(item.get("SO_No") or item.get("so_no")) or "-",
                _clean(item.get("SO_ITEM") or item.get("so_item")) or "-",
                _clean(item.get("plate_id") or item.get("item_id")) or "-",
                round(_as_float(item.get("weight")), 3),
                _clean(item.get("bin")) or "-",
                _clean(item.get("target_loading_bin") or lot.get("target_bin")) or "-",
                _clean(item.get("suggested_loading_point") or lot.get("suggested_loading_point")) or "-",
                _clean(item.get("handling_action")) or "KEEP",
                item.get("from_top") if item.get("from_top") is not None else "-",
                item.get("from_bottom") if item.get("from_bottom") is not None else "-",
                _clean(item.get("length")) or "-", _clean(item.get("width")) or "-", _clean(item.get("thickness")) or "-",
                _clean(item.get("status")) or "BLANK",
                _clean(item.get("FI_Rel_text")) or "-",
                _clean(item.get("Payment_Status") or item.get("payment_status")) or "-",
            ])
    last = ws.max_row
    _format_body(ws, header_row + 1, last, len(columns))
    for row in range(header_row + 1, last + 1):
        action = str(ws.cell(row, 13).value or "").upper()
        if action == "MOVE":
            for col in range(1, len(columns) + 1):
                ws.cell(row, col).fill = caution_fill
        elif action == "KEEP":
            ws.cell(row, 13).font = Font(name="Arial", size=9, bold=True, color=green)
    ws.freeze_panes = f"A{header_row+1}"
    ws.auto_filter.ref = f"A{header_row}:U{last}"
    _set_widths(ws, [14, 10, 10, 27, 17, 14, 10, 20, 9, 14, 14, 14, 11, 10, 11, 12, 12, 12, 22, 22, 22])
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    # Workbook-wide page/footer polish.
    for sheet in wb.worksheets:
        sheet.oddFooter.center.text = "Jindal Yard Manager - Finishing Preparation - DO Suggested"
        sheet.oddFooter.right.text = "Page &P of &N"
        sheet.sheet_properties.outlinePr.summaryBelow = True

    wb.save(path)
    return filename

def _generate_created_do_pdf(app: Any, do_key: str, lot: Dict[str, Any]) -> str:
    """Build the canonical Created-DO PDF as a maximum TWO-SIDED A4 document.

    Page 1 (front): Created DO / vehicle / selected optimizer load.
    Page 2 (back): EVERY eligible batch available under the operator-selected SO Nos,
    with YES/NO showing whether the batch is part of the Created DO.

    The PDF catalog requests long-edge duplex printing. PDF viewers/printer drivers may
    still expose their own duplex setting, but compatible viewers will inherit this request.
    Both pages are wrapped in KeepInFrame(shrink) so the file can never grow beyond two pages.
    """
    colors, TA_CENTER, A4, landscape, ParagraphStyle, getSampleStyleSheet, mm, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, PageBreak = _pdf_helpers()
    del landscape
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.pdfgen import canvas as pdf_canvas
    from reportlab.platypus import KeepInFrame

    filename = f"{do_key}.pdf"
    path = os.path.join(_attachment_dir(app), filename)
    page_size = A4
    page_w, page_h = page_size
    side = 9 * mm
    top_margin = 20 * mm
    bottom_margin = 12 * mm
    content_w = page_w - 2 * side
    frame_h = page_h - top_margin - bottom_margin - 2 * mm

    NAVY = colors.HexColor("#17365D"); BLUE = colors.HexColor("#2F5597"); ORANGE = colors.HexColor("#ED7D31")
    LIGHT = colors.HexColor("#F7F9FC"); GRID = colors.HexColor("#D6DEE8"); TEXT = colors.HexColor("#1F2937")
    MUTED = colors.HexColor("#667085"); ZEBRA = colors.HexColor("#FAFBFD"); SELECTED_BG = colors.HexColor("#E3F4E6")

    do_id = _clean(lot.get("delivery_order_id") or lot.get("display_do_id") or lot.get("load_id")) or "DO"
    vehicle_no = _clean(lot.get("vehicle_number")) or "-"

    def pdf_date(value: Any) -> str:
        raw = _clean(value)
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else (raw or "-")

    loading_date = pdf_date(lot.get("loading_date"))
    doc = SimpleDocTemplate(
        path,
        pagesize=page_size,
        leftMargin=side,
        rightMargin=side,
        topMargin=top_margin,
        bottomMargin=bottom_margin,
        title=f"Jindal Yard Dispatch {do_id} {vehicle_no}",
        author="Jindal Steel Yard Manager",
        allowSplitting=0,
    )

    styles = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=styles["BodyText"], fontName="Helvetica", fontSize=7.7, leading=9.2, textColor=TEXT)
    bold = ParagraphStyle("bold", parent=body, fontName="Helvetica-Bold")
    label = ParagraphStyle("label", parent=body, fontName="Helvetica-Bold", fontSize=6.6, leading=7.8, textColor=MUTED)
    title_style = ParagraphStyle("title", parent=bold, fontSize=14.5, leading=17, textColor=NAVY)
    title_right = ParagraphStyle("titleRight", parent=title_style, alignment=TA_RIGHT)
    date_right = ParagraphStyle("dateRight", parent=body, fontSize=8.2, leading=9.5, alignment=TA_RIGHT, textColor=MUTED)
    veh_label = ParagraphStyle("vehLabel", parent=label, fontSize=7.8, leading=9, textColor=MUTED)
    veh_value = ParagraphStyle("vehValue", parent=bold, fontSize=18, leading=21, textColor=NAVY)
    section = ParagraphStyle("section", parent=bold, fontSize=9.1, leading=10.6, textColor=NAVY, keepWithNext=1)
    cell = ParagraphStyle("cell", parent=body, fontSize=6.4, leading=7.5)
    cell_bold = ParagraphStyle("cellBold", parent=cell, fontName="Helvetica-Bold")
    cell_center = ParagraphStyle("cellCenter", parent=cell, alignment=TA_CENTER)
    cell_head = ParagraphStyle("cellHead", parent=cell_center, fontName="Helvetica-Bold", fontSize=6.2, leading=7.2, textColor=colors.white)
    note_style = ParagraphStyle("note", parent=body, fontSize=6.2, leading=7.4, textColor=MUTED)

    def esc(value: Any) -> str:
        return (_clean(value) or "-").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def P(value: Any, style=body):
        return Paragraph(esc(value), style)

    def PL(lines: List[Any], style=cell):
        return Paragraph("<br/>".join(esc(x) for x in lines), style)

    def draw_header(canvas, _doc):
        _draw_pdf_brand_header(
            canvas,
            app,
            page_size=page_size,
            title="YARD DISPATCH DELIVERY ORDER",
            right_text=f"{do_id} | {vehicle_no} | Loading Date: {loading_date}",
            navy=NAVY,
            orange=ORANGE,
            white=colors.white,
            mm=mm,
        )

    def draw_footer(canvas, total_pages: int):
        canvas.saveState()
        canvas.setStrokeColor(GRID); canvas.setLineWidth(0.4)
        canvas.line(side, 8.8 * mm, page_w - side, 8.8 * mm)
        canvas.setFillColor(MUTED); canvas.setFont("Helvetica", 6.2)
        if lot.get("quick_so_dispatch"):
            source_text = "Live Quick Dispatch"
        elif lot.get("manual_plan_dispatch"):
            source_text = "Uploaded Plan - User Truck"
        else:
            source_text = "Frozen Dispatch Plan"
        canvas.drawString(side, 5.6 * mm, source_text)
        canvas.drawCentredString(page_w / 2, 5.6 * mm, f"{do_id} | Vehicle {vehicle_no}")
        canvas.drawRightString(page_w - side, 5.6 * mm, f"Page {canvas.getPageNumber()} of {total_pages}")
        canvas.restoreState()

    class NumberedCanvas(pdf_canvas.Canvas):
        """Two-pass canvas plus duplex viewer preference."""
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states: List[Dict[str, Any]] = []
            try:
                self.setViewerPreference("Duplex", "DuplexFlipLongEdge")
                self.setViewerPreference("PrintScaling", "None")
            except Exception:
                pass

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                try:
                    self.setViewerPreference("Duplex", "DuplexFlipLongEdge")
                    self.setViewerPreference("PrintScaling", "None")
                except Exception:
                    pass
                draw_footer(self, total)
                super().showPage()
            super().save()

    # ------------------------------------------------------------------ FRONT / PAGE 1
    front: List[Any] = []
    title_tab = Table(
        [[P("DELIVERY ORDER CREATED", title_style), P(do_id, title_right)],
         [P("Yard Dispatch", ParagraphStyle("sub", parent=body, textColor=MUTED)), P(f"Loading Date: {loading_date}", date_right)]],
        colWidths=[content_w * 0.62, content_w * 0.38],
    )
    title_tab.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 0.5),
        ("LINEBELOW", (0, 1), (-1, 1), 0.8, ORANGE),
    ]))
    front.extend([title_tab, Spacer(1, 2.2 * mm)])

    veh_tab = Table([[P("VEHICLE NUMBER", veh_label)], [P(vehicle_no, veh_value)]], colWidths=[content_w])
    veh_tab.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 1.2, NAVY), ("BACKGROUND", (0, 0), (-1, -1), LIGHT),
        ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (0, 0), 3), ("BOTTOMPADDING", (0, 0), (0, 0), 0),
        ("TOPPADDING", (0, 1), (0, 1), 0), ("BOTTOMPADDING", (0, 1), (0, 1), 4),
    ]))
    front.extend([veh_tab, Spacer(1, 2.2 * mm)])

    weight_text, _sep, load_type_text = _dispatch_load_text(lot).partition(" - ")
    if lot.get("quick_so_dispatch"):
        plan_version_text = "Quick Dispatch"
    elif lot.get("manual_plan_dispatch"):
        plan_version_text = f"Plan V{int(lot.get('plan_version') or 0)} / User Truck"
    else:
        plan_version_text = f"Plan V{int(lot.get('plan_version') or 0)}"

    summary_rows = [
        ("pair", "Loading Date", loading_date, "Source", plan_version_text),
        ("pair", "Created DO", do_id, "Load Weight", weight_text),
        ("pair", "Requested Weight", f"{_as_float(lot.get('requested_truck_capacity_t')):.2f} T" if _as_float(lot.get('requested_truck_capacity_t')) else (load_type_text or "-"), "Vehicle Type", _clean(lot.get("vehicle_type")) or "-"),
        ("wide", "Customer(s)", _clean(lot.get("sold_to_party_name") or lot.get("customer"))),
        ("pair", "Ship To", _clean(lot.get("ship_to_party_name")), "Destination", _clean(lot.get("ship_to_party_city") or lot.get("city"))),
        ("wide", "SO No(s)", _lot_so_numbers_text(lot)),
        ("pair", "Target Bin", _clean(lot.get("target_bin")) or "-", "Loading Point", _clean(lot.get("suggested_loading_point")) or "-"),
        ("pair", "Priority", _lot_priority_text(lot), "Source Bins", ", ".join(str(b) for b in (lot.get("source_bins") or [])) or "-"),
    ]
    sum_data: List[List[Any]] = []
    sum_style: List[Any] = [
        ("BOX", (0, 0), (-1, -1), 0.5, GRID), ("INNERGRID", (0, 0), (-1, -1), 0.25, GRID),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BACKGROUND", (0, 0), (0, -1), LIGHT), ("BACKGROUND", (2, 0), (2, -1), LIGHT),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 2.2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
    ]
    for r, row in enumerate(summary_rows):
        if row[0] == "wide":
            sum_data.append([P(row[1], label), P(row[2], body), "", ""])
            sum_style.append(("SPAN", (1, r), (3, r)))
            sum_style.append(("BACKGROUND", (2, r), (2, r), colors.white))
        else:
            sum_data.append([P(row[1], label), P(row[2], body), P(row[3], label), P(row[4], body)])
    sum_tab = Table(sum_data, colWidths=[26 * mm, 69 * mm, 27 * mm, 70 * mm])
    sum_tab.setStyle(TableStyle(sum_style))
    front.extend([sum_tab, Spacer(1, 2.5 * mm)])

    items = list(lot.get("items") or [])
    selected_weight_total = sum(_as_float(x.get("weight")) for x in items)
    front.extend([P(f"SELECTED LOAD - {len(items)} BATCH{'ES' if len(items) != 1 else ''} / {selected_weight_total:.2f} T", section), Spacer(1, 1 * mm)])
    headers = ["#", "Batch", "SO / Item / Customer", "Wt", "From", "To", "T / W / L / Pcs", "Action"]
    rows: List[List[Any]] = [[P(h, cell_head) for h in headers]]
    for idx, item in enumerate(items, start=1):
        current = _clean(item.get("bin")) or "-"
        target = _clean(item.get("target_loading_bin") or lot.get("target_bin")) or "-"
        action = _clean(item.get("handling_action")) or "KEEP"
        customer = _clean(item.get("sold_to_party_name") or item.get("customer")) or "-"
        rows.append([
            P(str(idx), cell_center),
            P(item.get("plate_id") or item.get("item_id"), cell_bold),
            PL([f"SO {_clean(item.get('SO_No') or item.get('so_no')) or '-'} / Item {_clean(item.get('SO_ITEM') or item.get('so_item')) or '-'}", customer]),
            P(f"{_as_float(item.get('weight')):.2f}", cell_center),
            P(current, cell_center),
            P(target, cell_center),
            PL([f"T {_clean(item.get('thickness')) or '-'} / W {_clean(item.get('width')) or '-'}", f"L {_clean(item.get('length')) or '-'} / Pcs {_clean(item.get('pieces')) or '-'}"]),
            PL([action, f"Top {_clean(item.get('from_top')) or '-'} / Bottom {_clean(item.get('from_bottom')) or '-'}"], cell_center),
        ])
    if not items:
        rows.append([P("-", cell_center)] + [P("No batch details available", cell)] + [P("", cell)] * 6)
    bt = Table(rows, repeatRows=1, colWidths=[6 * mm, 24 * mm, 43 * mm, 11 * mm, 16 * mm, 16 * mm, 49 * mm, 27 * mm])
    bt_style: List[Any] = [
        ("BACKGROUND", (0, 0), (-1, 0), BLUE), ("BOX", (0, 0), (-1, -1), 0.45, GRID), ("INNERGRID", (0, 0), (-1, -1), 0.2, GRID),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 2.2), ("RIGHTPADDING", (0, 0), (-1, -1), 2.2),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]
    for r in range(2, len(rows), 2):
        bt_style.append(("BACKGROUND", (0, r), (-1, r), ZEBRA))
    bt.setStyle(TableStyle(bt_style))
    front.append(bt)

    # ------------------------------------------------------------------ BACK / PAGE 2
    # New manual-truck snapshots carry selected_so_available_items. Older snapshots fall
    # back to same_so_available_items, then to selected items so every Created DO stays printable.
    avail = [x for x in (lot.get("selected_so_available_items") or lot.get("same_so_available_items") or items) if isinstance(x, dict)]
    avail_weight = sum(_as_float(x.get("weight")) for x in avail)
    back: List[Any] = [
        P(f"ALL AVAILABLE BATCHES IN SELECTED SO Nos - {len(avail)} BATCH{'ES' if len(avail) != 1 else ''} / {avail_weight:.2f} T", section),
        Spacer(1, 0.8 * mm),
        P(f"Selected SO Nos: {_lot_so_numbers_text(lot)}. YES = batch used in this Created DO. Dimensions are Thickness / Width / Length / Pieces.", note_style),
        Spacer(1, 1.2 * mm),
    ]

    def _c(value: Any) -> str:
        return _clean(value) or "-"

    split_at = (len(avail) + 1) // 2
    panels = [avail[:split_at], avail[split_at:]]
    n_rows = max(1, max(len(x) for x in panels) + 1)
    # Compact but readable; KeepInFrame is the final hard guarantee that this stays on page 2.
    panel_available_h = frame_h - 18 * mm
    pad = 0.55
    fs = min(5.2, ((panel_available_h - 5) / max(1, n_rows) - 2 * pad) / 1.08)
    fs = max(2.2, int(fs * 20) / 20.0)
    lead = round(fs * 1.08, 2)
    a_headers = ["#", "Batch", "SO/It", "Cust", "Wt", "Bin", "T/W/L/Pcs", "Sel"]
    a_widths = [5 * mm, 18 * mm, 15 * mm, 15 * mm, 8 * mm, 12 * mm, 16 * mm, 7 * mm]

    def compact_table(rows_in: List[Dict[str, Any]], start_no: int):
        data: List[List[str]] = [a_headers]
        style: List[Any] = [
            ("FONTNAME", (0, 0), (-1, -1), "Helvetica"), ("FONTSIZE", (0, 0), (-1, -1), fs), ("LEADING", (0, 0), (-1, -1), lead),
            ("BACKGROUND", (0, 0), (-1, 0), BLUE), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("TEXTCOLOR", (0, 1), (-1, -1), TEXT),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("BOX", (0, 0), (-1, -1), 0.35, GRID), ("INNERGRID", (0, 0), (-1, -1), 0.18, GRID),
            ("LEFTPADDING", (0, 0), (-1, -1), 0.8), ("RIGHTPADDING", (0, 0), (-1, -1), 0.8),
            ("TOPPADDING", (0, 0), (-1, -1), pad), ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
            ("FONTNAME", (1, 1), (1, -1), "Helvetica-Bold"),
        ]
        for offset, x in enumerate(rows_in, start=1):
            is_sel = bool(x.get("selected")) or _clean(x.get("selected_in_do")).upper() == "YES"
            so = dispatch_core._norm_so_no(x.get("SO_No") or x.get("so_no")) or "-"
            item_no = dispatch_core._norm_so_item(x.get("SO_ITEM") or x.get("so_item")) or "-"
            customer = _c(x.get("sold_to_party") or x.get("sold_to_party_name") or x.get("customer"))
            data.append([
                str(start_no + offset - 1),
                _c(x.get("plate_id") or x.get("item_id")),
                f"{so}/{item_no}",
                customer,
                f"{_as_float(x.get('weight')):.2f}",
                _c(x.get("bin")),
                f"{_c(x.get('thickness'))}/{_c(x.get('width'))}/{_c(x.get('length'))}/{_c(x.get('pieces'))}",
                "YES" if is_sel else "NO",
            ])
            if is_sel:
                style.append(("BACKGROUND", (0, offset), (-1, offset), SELECTED_BG))
                style.append(("FONTNAME", (7, offset), (7, offset), "Helvetica-Bold"))
            elif offset % 2 == 0:
                style.append(("BACKGROUND", (0, offset), (-1, offset), ZEBRA))
        t = Table(data, colWidths=a_widths, rowHeights=lead + 2 * pad)
        t.setStyle(TableStyle(style))
        return t

    left_t = compact_table(panels[0], 1)
    right_t = compact_table(panels[1], split_at + 1) if panels[1] else ""
    outer = Table([[left_t, right_t]], colWidths=[content_w / 2, content_w / 2])
    outer.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    back.append(outer)

    # Exactly two page-sized flowables separated by one page break. KeepInFrame(shrink)
    # makes extremely long batch lists scale down rather than creating page 3.
    story: List[Any] = [
        KeepInFrame(content_w, frame_h, front, mode="shrink"),
        PageBreak(),
        KeepInFrame(content_w, frame_h, back, mode="shrink"),
    ]
    doc.build(story, onFirstPage=draw_header, onLaterPages=draw_header, canvasmaker=NumberedCanvas)
    return filename

def _ensure_created_pdf_available(app: Any, db_path: str, do_key: str, record: Dict[str, Any]) -> Dict[str, Any]:
    """Guarantee that a Created DO has its canonical PDF so the browser can print it.

    The normal path already stores the file name (WhatsApp step).  This only fills the gap when
    that step did not complete.  It never touches WhatsApp status/attempts and never sends
    anything; the send lock makes it safe against a concurrent WhatsApp step for the same DO.
    """
    try:
        with _WHATSAPP_SEND_LOCK:
            current = _load_created_order(db_path, do_key) or record
            name = os.path.basename(_clean(current.get("attachment_filename")))
            if name and os.path.isfile(os.path.join(_attachment_dir(app), name)):
                return current
            lot = dict(current.get("lot") or {})
            lot["vehicle_number"] = _clean(current.get("vehicle_number")) or _clean(lot.get("vehicle_number"))
            filename = _generate_created_do_pdf(app, do_key, lot)
            with _PLAN_DB_LOCK, _db_connect(db_path) as con:
                con.execute("UPDATE dispatch_created_orders SET attachment_filename=? WHERE do_key=?", (filename, do_key))
                con.commit()
            return _load_created_order(db_path, do_key) or current
    except Exception:
        app.logger.exception("Dispatch Created-DO PDF could not be prepared for printing (%s)", do_key)
        return record


def _whatsapp_display_date(value: Any) -> str:
    """Display ISO dates clearly to the loading and finishing teams."""
    raw = _clean(value)
    try:
        return datetime.strptime(raw[:10], "%Y-%m-%d").strftime("%d-%m-%Y")
    except (ValueError, TypeError):
        return raw or "-"


def _whatsapp_short(value: Any, limit: int = 100) -> str:
    """Keep phone captions readable; full batch/SO details remain in the PDFs."""
    raw = _clean(value) or "-"
    return raw if len(raw) <= limit else raw[:max(0, limit - 4)].rstrip() + " ..."


def _whatsapp_caption_limit(message: str) -> str:
    """Conservatively keep document captions under WhatsApp's common 1024-char limit."""
    if len(message) <= 1000:
        return message
    lines = message.splitlines()
    while lines and len("\n".join(lines) + "\nRefer to the attached report for full details.") > 1000:
        lines.pop(-2 if len(lines) > 1 else -1)
    return "\n".join(lines).rstrip() + "\nRefer to the attached report for full details."


def _build_created_whatsapp_fields(lot: Dict[str, Any]) -> str:
    """Created DO notification text only; the canonical PDF stays unchanged."""
    do_id = _clean(lot.get("delivery_order_id") or lot.get("display_do_id") or lot.get("load_id")) or "DO"
    ship = _clean(lot.get("ship_to_party_name")) or "-"
    city = _clean(lot.get("ship_to_party_city") or lot.get("city")) or "-"
    priority = _lot_priority_text(lot)
    lines = [
        "*JINDAL STEEL | PLATE MILL*",
        "*DELIVERY ORDER CREATED*",
        "",
        f"*DO Number:* {do_id}",
        f"*Vehicle:* {_clean(lot.get('vehicle_number')) or '-'}",
        f"*Loading Date:* {_whatsapp_display_date(lot.get('loading_date'))}",
        "",
        f"*Customer:* {_whatsapp_short(lot.get('sold_to_party_name') or lot.get('customer'), 85)}",
        f"*Ship To:* {_whatsapp_short(ship, 75)}",
        f"*Destination:* {_whatsapp_short(city, 65)}",
        f"*SO Number(s):* {_whatsapp_short(_lot_so_numbers_text(lot), 110)}",
        f"*SO / Items:* {_whatsapp_short(_format_so_items(lot), 140)}",
        "",
        f"*Load:* {_dispatch_load_text(lot)}",
        f"*Vehicle Type:* {_clean(lot.get('vehicle_type')) or '-'}",
        f"*Priority:* {priority or '-'}",
        f"*Target Bin:* {_clean(lot.get('target_bin')) or '-'}",
        f"*Loading Point:* {_clean(lot.get('suggested_loading_point')) or '-'}",
        f"*Finishing:* {_whatsapp_short(_finishing_summary(lot), 110)}",
        "",
        "*ACTION REQUIRED:* Verify the vehicle, batch details and loading point against the attached DO PDF before loading.",
        "*Attachment:* Created Delivery Order PDF",
    ]
    return _whatsapp_caption_limit("\n".join(lines))


def _build_preparation_whatsapp_fields(plan: Dict[str, Any], summary: Dict[str, Any]) -> str:
    """Preparation message text only; existing PDF and Excel remain unchanged."""
    move_batches = int(summary.get("finishing_move_batches") or 0)
    move_weight = _as_float(summary.get("finishing_move_weight"))
    loading_date = _clean(plan.get("loading_date"))
    is_tomorrow = loading_date == (_now_ist().date() + timedelta(days=1)).isoformat()
    when = "TOMORROW'S" if is_tomorrow else "DAILY"
    return _whatsapp_caption_limit("\n".join([
        "*JINDAL STEEL | PLATE MILL*",
        f"*{when} DISPATCH PREPARATION PLAN*",
        "",
        f"*Loading Date:* {_whatsapp_display_date(loading_date)}",
        f"*Plan Version:* V{int(plan.get('version') or 0)}",
        "*Status:* SUGGESTED DOs - NOT CREATED",
        "",
        "*DISPATCH SUMMARY*",
        f"Plan FG Weight: {_as_float(summary.get('plan_weight')):.2f} T",
        f"Suggested DOs: {int(summary.get('suggested_do_count') or 0)}",
        f"Truck Loads: {int(summary.get('truck_load_count') or 0)} | NTL: {int(summary.get('ntl_count') or 0)}",
        f"Suggested Weight: {_as_float(summary.get('suggested_do_weight')):.2f} T",
        "",
        "*FINISHING PREPARATION*",
        f"Batches to Move: {move_batches}",
        f"Movement Weight: {move_weight:.2f} T",
        "",
        "*ACTION REQUIRED:* Finishing team to verify batch locations and complete the movements in the attached plan before loading.",
        "*Attachments:* Preparation PDF + Batch Movement Excel",
        "*Note:* Created DOs will be issued separately after vehicle details are entered.",
    ]))


def _build_preparation_excel_whatsapp_fields(plan: Dict[str, Any], summary: Dict[str, Any]) -> List[tuple]:
    loading_date = _clean(plan.get("loading_date"))
    tomorrow = (_now_ist().date() + timedelta(days=1)).isoformat()
    message = "DO SUGGESTED - TOMORROW'S EXCEL WORKING SHEET" if loading_date == tomorrow else "DO SUGGESTED - EXCEL WORKING SHEET"
    return [
        ("Message", message),
        ("Loading_Date", loading_date),
        ("Plan_Version", str(int(plan.get("version") or 0))),
        ("Suggested_DOs", str(int(summary.get("suggested_do_count") or 0))),
        ("Suggested_Weight", f"{_as_float(summary.get('suggested_do_weight')):.2f} T"),
        ("Instruction", "Finishing working Excel: Suggested DO summary and batch movement list. These are NOT Created DOs."),
    ]

def _gateway_send(
    message: str,
    attachment_filenames: Any,
    *,
    app: Any,
    idempotency_key: str = "",
) -> Tuple[str, str, str]:
    """Queue a message and local PDF/Excel files through the independent gateway.

    HTTP 202 means accepted into the gateway queue, not delivered on WhatsApp.
    Return legacy SENT for Dispatch's unchanged status/printing/audit contract;
    the response text explicitly records QUEUED and the gateway message ID.
    """
    if not WHATSAPP_GATEWAY_URL:
        return "FAILED", "", "Set WHATSAPP_GATEWAY_URL for the gateway website (port 8090)."
    if not WHATSAPP_GATEWAY_API_KEY:
        return "FAILED", "", "Set WHATSAPP_GATEWAY_API_KEY from the gateway API keys page."
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,79}", DISPATCH_WHATSAPP_GROUP_ALIAS):
        return "FAILED", "", "Set a valid approved DISPATCH_WHATSAPP_GROUP_ALIAS (e.g. DISPATCH_TEST)."
    if not WHATSAPP_GATEWAY_URL.startswith(("http://", "https://")):
        return "FAILED", "", "WHATSAPP_GATEWAY_URL must begin with http:// or https://."

    names = [attachment_filenames] if isinstance(attachment_filenames, str) else list(attachment_filenames or [])
    if not names:
        return "FAILED", "", "No WhatsApp attachment specified."

    # Files come directly from the ORIGINAL local PDF/Excel generators.
    # Nothing is fetched back from a public URL and neither file is rewritten.
    paths = []
    base = Path(_attachment_dir(app)).resolve()
    for name in names:
        filename = os.path.basename(_clean(name))
        path = (base / filename).resolve()
        if not filename or path.parent != base or not path.is_file():
            return "FAILED", "", f"WhatsApp attachment not found or invalid: {filename or '(empty)'}"
        paths.append(path)

    endpoint = WHATSAPP_GATEWAY_URL + "/api/v1/messages/media"
    data = {
        "recipient_type": "group",
        "group_alias": DISPATCH_WHATSAPP_GROUP_ALIAS,
        "message": message,
    }
    if idempotency_key:
        data["idempotency_key"] = idempotency_key[:200]

    try:
        from contextlib import ExitStack
        import mimetypes
        with ExitStack() as opened:
            files = []
            for path in paths:
                mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                files.append(("files", (path.name, opened.enter_context(path.open("rb")), mime)))
            # Bypass corporate proxy settings for the private gateway/LAN path.
            with requests.Session() as http:
                http.trust_env = False
                response = http.post(
                    endpoint,
                    headers={"Authorization": "Bearer " + WHATSAPP_GATEWAY_API_KEY,
                             "Accept": "application/json"},
                    data=data,
                    files=files,
                    timeout=(5, max(30, DISPATCH_ALERT_TIMEOUT_SECONDS)),
                    allow_redirects=False,
                )
    except requests.Timeout as exc:
        return "FAILED", "", "Gateway upload timed out; check Message history before retry (submission may be queued)."
    except requests.RequestException as exc:
        return "FAILED", "", "Gateway connection failed: " + str(exc)[:250]
    except OSError as exc:
        return "FAILED", "", "Unable to read dispatch attachment: " + str(exc)[:250]

    try:
        result = response.json()
    except ValueError:
        result = {}
    if response.status_code == 202 and isinstance(result, dict) and result.get("success"):
        msg_id = result.get("message_id")
        queued_status = _clean(result.get("status")) or "queued"
        details = (f"GATEWAY_QUEUED message_id={msg_id} status={queued_status} "
                   f"group={DISPATCH_WHATSAPP_GROUP_ALIAS} attachments={','.join(p.name for p in paths)}; "
                   "submission accepted, not yet confirmed delivered")
        # SENT is the existing Dispatch 'request accepted' status; the gateway
        # message history separately tracks queued/processing/submitted/unknown.
        return "SENT", details, ""

    error = _clean(result.get("error")) if isinstance(result, dict) else ""
    if response.status_code in (301, 302, 303, 307, 308):
        error = "Gateway URL redirected. Configure the final API URL directly; credentials were not forwarded."
    if not error:
        error = f"HTTP {response.status_code}: unexpected gateway response"
    return "FAILED", f"HTTP {response.status_code}", error[:600]


def _save_plan_notification_result(db_path: str, plan_id: int, status: str, filename: str, response_text: str = "", error_text: str = "") -> Dict[str, Any]:
    now = _now_iso()
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        con.execute(
            """
            INSERT INTO dispatch_plan_notifications(plan_id,notification_type,status,sent_at,attempts,last_error,response,attachment_filename)
            VALUES (?,?,?,?,1,?,?,?)
            ON CONFLICT(plan_id,notification_type) DO UPDATE SET
              status=excluded.status,
              sent_at=CASE WHEN excluded.status='SENT' THEN excluded.sent_at ELSE dispatch_plan_notifications.sent_at END,
              attempts=COALESCE(dispatch_plan_notifications.attempts,0)+1,
              last_error=excluded.last_error,
              response=excluded.response,
              attachment_filename=excluded.attachment_filename
            """,
            (int(plan_id), PREPARATION_NOTIFICATION, status, now if status == "SENT" else None, error_text[:4000], response_text[:4000], filename),
        )
        con.commit()
    return _load_notification(db_path, plan_id)


def _send_preparation_whatsapp(app: Any, db_path: str, plan_id: int, *, force: bool = False) -> Dict[str, Any]:
    with _WHATSAPP_SEND_LOCK:
        existing = _load_notification(db_path, plan_id)
        if existing.get("status") == "SENT" and not force:
            return existing
        plan = _load_plan(db_path, plan_id)
        if not plan:
            raise ValueError("Dispatch plan was not found.")
        suggestions = [x.get("lot") or {} for x in _load_suggestions(db_path, plan_id) if int(x.get("is_full") or 0)]
        summary = dict((plan.get("reconciliation") or {}).get("summary") or {})
        pdf_filename = _generate_preparation_pdf(app, plan, suggestions, summary)
        excel_filename = _generate_preparation_excel(app, plan, suggestions, summary)

        # One API job with the existing PDF first (caption) and Excel second.
        # A deliberate resend creates a NEW key; a non-force retry reuses the
        # same key so a lost HTTP response cannot silently duplicate the report.
        idem = f"dispatch-preparation:{plan_id}:v{int(plan.get('version') or 0)}"
        if force:
            idem += ":resend:" + os.urandom(8).hex()
        try:
            status, response_text, error_text = _gateway_send(
                _build_preparation_whatsapp_fields(plan, summary),
                [pdf_filename, excel_filename],
                app=app,
                idempotency_key=idem,
            )
        except Exception as exc:
            app.logger.exception("Dispatch preparation WhatsApp failed for plan %s", plan_id)
            status, response_text, error_text = "FAILED", "", str(exc)

        # Keep the PDF primary attachment and the exact existing DB/UI schema.
        # The Excel remains attached; both are now submitted in one gateway job.
        response_text = f"{response_text}\nexcel_attachment={excel_filename}"
        result = _save_plan_notification_result(db_path, plan_id, status, pdf_filename, response_text, error_text)
        _audit(
            db_path, plan_id,
            "PREPARATION_WHATSAPP_SENT" if status == "SENT" else "PREPARATION_WHATSAPP_FAILED",
            {
                "error": error_text,
                "program": "Independent WhatsApp Gateway",
                "pdf_attachment": pdf_filename,
                "excel_attachment": excel_filename,
                "pdf_status": status,
                "excel_status": status,
                "pdf_program": "Independent WhatsApp Gateway",
                "excel_program": "Independent WhatsApp Gateway",
            },
        )
        return result


def _created_row_payload(row: sqlite3.Row) -> Dict[str, Any]:
    rec = dict(row)
    rec["lot"] = _json_load(rec.pop("snapshot_json", None), {})
    filename = _clean(rec.get("attachment_filename"))
    rec["attachment_url"] = f"/dispatch/whatsapp-attachment/{filename}" if filename else ""
    return rec


def _save_created_order(
    db_path: str,
    do_key: str,
    lot: Dict[str, Any],
    vehicle_number: str,
) -> Dict[str, Any]:
    _ensure_dispatch_schema(db_path)
    existing = _load_created_order(db_path, do_key)
    if existing and not int(existing.get("is_restored") or 0):
        return existing
    created_at = _now_iso()
    snapshot = dict(lot)
    snapshot["vehicle_number"] = vehicle_number
    snapshot_json = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), default=str)
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        con.execute(
            """
            INSERT INTO dispatch_created_orders(
              do_key,created_at,snapshot_json,whatsapp_status,vehicle_number,loading_date,plan_id,plan_version,display_do_id,is_restored,restored_at
            ) VALUES (?,?,?,'PENDING',?,?,?,?,?,0,NULL)
            ON CONFLICT(do_key) DO UPDATE SET
              created_at=excluded.created_at,
              snapshot_json=excluded.snapshot_json,
              whatsapp_status='PENDING',
              whatsapp_sent_at=NULL,
              whatsapp_last_error=NULL,
              whatsapp_response=NULL,
              vehicle_number=excluded.vehicle_number,
              loading_date=excluded.loading_date,
              plan_id=excluded.plan_id,
              plan_version=excluded.plan_version,
              display_do_id=excluded.display_do_id,
              is_restored=0,
              restored_at=NULL
            """,
            (
                do_key, created_at, snapshot_json, vehicle_number, _clean(snapshot.get("loading_date")),
                int(snapshot.get("plan_id") or 0) or None, int(snapshot.get("plan_version") or 0) or None,
                _clean(snapshot.get("delivery_order_id") or snapshot.get("display_do_id") or snapshot.get("load_id")),
            ),
        )
        con.execute("UPDATE dispatch_suggested_orders SET status='CREATED',updated_at=? WHERE do_key=?", (created_at, do_key))
        con.commit()
    # Batch-level reservation state is additive: every newly/re-created DO starts ACTIVE.
    # If this process stops before the rows are written, missing state still defaults to ACTIVE,
    # so there is no window in which material becomes incorrectly available.
    _activate_created_order_batches(db_path, do_key, snapshot)
    return _load_created_order(db_path, do_key) or {}


def _update_created_whatsapp(db_path: str, do_key: str, *, status: str, filename: str, response_text: str = "", error_text: str = "") -> Dict[str, Any]:
    sent_at = _now_iso() if status == "SENT" else None
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        con.execute(
            """
            UPDATE dispatch_created_orders SET
              whatsapp_status=?,
              whatsapp_sent_at=CASE WHEN ?='SENT' THEN ? ELSE whatsapp_sent_at END,
              whatsapp_attempts=COALESCE(whatsapp_attempts,0)+1,
              whatsapp_last_error=?,whatsapp_response=?,attachment_filename=?
            WHERE do_key=?
            """,
            (status, status, sent_at, error_text[:4000], response_text[:4000], filename, do_key),
        )
        con.commit()
    return _load_created_order(db_path, do_key) or {}


def _send_created_whatsapp(app: Any, db_path: str, do_key: str, *, force: bool = False) -> Dict[str, Any]:
    with _WHATSAPP_SEND_LOCK:
        record = _load_created_order(db_path, do_key)
        if not record:
            raise ValueError("Created DO was not found.")
        if record.get("whatsapp_status") == "SENT" and not force:
            return record
        lot = dict(record.get("lot") or {})
        lot["vehicle_number"] = _clean(record.get("vehicle_number")) or _clean(lot.get("vehicle_number"))
        filename = _generate_created_do_pdf(app, do_key, lot)
        try:
            status, response_text, error_text = _gateway_send(
                _build_created_whatsapp_fields(lot), filename, app=app,
                idempotency_key=(
                    f"dispatch-created:{do_key}:resend:{os.urandom(8).hex()}" if force
                    else f"dispatch-created:{do_key}:{_clean(record.get('created_at'))}"
                ),
            )
        except Exception as exc:
            app.logger.exception("Dispatch Created-DO WhatsApp failed for %s", do_key)
            status, response_text, error_text = "FAILED", "", str(exc)
        updated = _update_created_whatsapp(db_path, do_key, status=status, filename=filename, response_text=response_text, error_text=error_text)
        _audit(
            db_path, int(updated.get("plan_id") or 0) or None,
            "DO_WHATSAPP_SENT" if status == "SENT" else "DO_WHATSAPP_FAILED",
            {"do_key": do_key, "vehicle_number": updated.get("vehicle_number"), "sent_at": updated.get("whatsapp_sent_at"), "error": error_text},
        )
        return updated


def _restore_created_order(db_path: str, do_key: str) -> Dict[str, Any]:
    record = _load_created_order(db_path, do_key)
    if not record:
        raise ValueError("Created DO was not found.")
    now = _now_iso()
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        con.execute("UPDATE dispatch_created_orders SET is_restored=1,restored_at=? WHERE do_key=?", (now, do_key))
        con.execute("UPDATE dispatch_suggested_orders SET status='FROZEN',updated_at=? WHERE do_key=?", (now, do_key))
        con.commit()
    _audit(
        db_path, int(record.get("plan_id") or 0) or None, "DO_RESTORED",
        {
            "do_key": do_key, "display_do_id": record.get("display_do_id"),
            "vehicle_number": record.get("vehicle_number"), "whatsapp_status": record.get("whatsapp_status"),
            "whatsapp_sent_at": record.get("whatsapp_sent_at"),
        },
    )
    return {"do_key": do_key, "restored_at": now}


def _freeze_plan(db_path: str, plan_id: int) -> None:
    now = _now_iso()
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        plan = con.execute("SELECT status FROM dispatch_plans WHERE id=?", (int(plan_id),)).fetchone()
        if not plan:
            raise ValueError("Dispatch plan was not found.")
        if plan["status"] == "SUPERSEDED":
            raise ValueError("This plan version has been superseded. Open the active version instead.")
        if plan["status"] == "CANCELLED":
            raise ValueError("This plan version is cancelled.")
        if plan["status"] == "DRAFT":
            # Freeze all current snapshots in one transaction; no partial batch freeze.
            con.execute("UPDATE dispatch_plans SET status='FROZEN',confirmed_at=? WHERE id=?", (now, int(plan_id)))
            con.execute("UPDATE dispatch_suggested_orders SET status='FROZEN',frozen_at=?,updated_at=? WHERE plan_id=? AND status='SUGGESTED'", (now, now, int(plan_id)))
            con.execute("UPDATE dispatch_suggested_orders SET status='INCOMPLETE_FROZEN',frozen_at=?,updated_at=? WHERE plan_id=? AND status='INCOMPLETE'", (now, now, int(plan_id)))
            con.commit()
    _audit(db_path, plan_id, "PLAN_CONFIRMED", {"frozen_at": now})


def _parse_loading_date(value: Any) -> str:
    raw = _clean(value)
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except Exception as exc:
        raise ValueError("Choose a valid Loading / Dispatch Date.") from exc
    return parsed.isoformat()


def _public_error(message: str) -> Dict[str, Any]:
    return {"ok": False, "error": message}


# -----------------------------------------------------------------------------
# Quick SO Dispatch - live Google Sheet, no uploaded plan required
# -----------------------------------------------------------------------------

def _quick_so_numbers(values: Any) -> List[str]:
    if isinstance(values, str):
        values = [values]
    seen = set()
    out: List[str] = []
    for raw in values or []:
        value = dispatch_core._norm_so_no(raw)
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    out.sort(key=lambda v: (0, int(v)) if v.isdigit() else (1, v))
    return out


def _quick_customer_keys(values: Any) -> List[str]:
    """Normalize one or many selected customer identities while keeping old clients working."""
    if isinstance(values, str):
        values = [values]
    seen = set()
    out: List[str] = []
    for raw in values or []:
        value = dispatch_core._norm_customer(raw)
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _quick_so_do_key(lot: Dict[str, Any]) -> str:
    return "quick-" + _stable_do_key(lot)


def _build_quick_so_payload(
    app: Any,
    db_path: str,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
    zones_provider: Callable[[], List[dict]],
    selected_so_numbers: List[str],
    requested_capacity: Any,
    selected_customer_keys: Any = "",
    allow_short_with_odc: bool = False,
) -> Dict[str, Any]:
    selected = _quick_so_numbers(selected_so_numbers)
    customer_keys = _quick_customer_keys(selected_customer_keys)
    nominal = dispatch_core.normalize_requested_truck_capacity(requested_capacity)
    band_min, band_max = dispatch_core.requested_truck_band(nominal)
    created = _load_quick_created_orders(db_path)
    if not selected:
        return {
            "ok": True,
            "version": DISPATCH_PAGE_VERSION,
            "mode": "QUICK_SO",
            "selected_so_numbers": [],
            "requested_truck_capacity_t": nominal,
            "allowed_min_tons": band_min,
            "allowed_max_tons": band_max,
            "suggestions": [],
            "incomplete": [],
            "summary": {"selected_so_count": 0, "eligible_fg_weight": 0.0, "eligible_batches": 0, "truck_loads": 0, "valid_load_found": False, "suggested_do_weight": 0.0},
            "created": created,
        }

    assigned_bins = dispatch_core._get_dispatch_assigned_bins(get_active_bin_entries)
    zones = zones_provider() if zones_provider else []
    reserved = _quick_so_reserved_batch_ids(db_path)
    core_payload = dispatch_core.build_quick_so_dispatch_from_bins(
        assigned_bins,
        zones,
        selected,
        requested_capacity=nominal,
        selected_customer_key=customer_keys,
        reserved_batch_ids=reserved,
        max_units=1,
        allow_short_with_odc=bool(allow_short_with_odc),
    )
    enriched = _enrich_dispatch_payload(core_payload, assigned_bins, zones)
    suggestions: List[dict] = []
    today = _now_ist().date().isoformat()
    next_number = _next_quick_do_number(db_path)
    for raw in enriched.get("units") or []:
        if not raw.get("is_full_truck_load"):
            continue
        lot = dict(raw)
        lot["quick_so_dispatch"] = True
        lot["user_selected_dispatch"] = True
        lot["quick_selected_so_numbers"] = selected
        lot["selected_so_numbers"] = selected
        lot["requested_truck_capacity_t"] = nominal
        lot["selected_customer_keys"] = customer_keys
        lot["selected_customer_key"] = customer_keys[0] if len(customer_keys) == 1 else ""
        lot["odc_short_topup_enabled"] = bool(allow_short_with_odc)
        lot["allowed_min_tons"] = band_min
        lot["allowed_max_tons"] = band_max
        lot["loading_date"] = today
        lot["plan_id"] = None
        lot["plan_version"] = 0
        lot["do_key"] = _quick_so_do_key(lot)
        label = f"QDO-{next_number:02d}"
        lot["load_id"] = label
        lot["delivery_order_id"] = label
        lot["display_do_id"] = label
        suggestions.append(lot)
        break

    quick_meta = core_payload.get("quick_so") if isinstance(core_payload.get("quick_so"), dict) else {}
    eligible_weight = _as_float(quick_meta.get("eligible_weight"))
    eligible_batches = int(quick_meta.get("eligible_batches") or 0)
    valid = bool(suggestions)
    suggested_weight = round(sum(_as_float(x.get("total_weight")) for x in suggestions), 3)
    return {
        "ok": True,
        "version": DISPATCH_PAGE_VERSION,
        "mode": "QUICK_SO",
        "selected_so_numbers": selected,
        "selected_customer_keys": customer_keys,
        "selected_customer_key": customer_keys[0] if len(customer_keys) == 1 else "",
        "requested_truck_capacity_t": nominal,
        "allowed_min_tons": band_min,
        "allowed_max_tons": band_max,
        "rules": {
            "fg_rule": "Only live Google Sheet Status = FG material is eligible.",
            "product_type_rule": "Live Plate / CTL Plate material is eligible. BATCH-V_PDTYPE is used when present, with the canonical PL/Plate classifier as a safe fallback for genuine plate rows.",
            "customer_rule": "The operator may select one or more customers. Customer, Sold-to and Ship-to party/code may differ inside one truck; every selected SO must have the same Ship to party City.",
            "so_rule": "One or more SO Nos explicitly selected by the operator form the candidate pool after selected-customer validation and Ship to party City compatibility validation.",
            "so_item_rule": "SO_ITEM is traceability only and never splits the selected pool.",
            "truck_rule": f"Requested truck weight is {nominal:.2f} T; the whole-batch load must finish between {band_min:.2f} T and {band_max:.2f} T.",
            "ntl_rule": "Manual user-selected truck building never creates a new NTL. Existing plan NTLs may still be created as NTL DOs, or their SOs may be moved into the Quick Truck Builder and clubbed with compatible SOs/customers sharing the same Ship to party City.",
            "handling_rule": "After the truck band is satisfied: prefer One-Bin Ready, then fewer source bins, fewer movements, lower movement tonnage and finally closeness to nominal capacity.",
            "odc_short_topup_rule": "Optional only: if ODC-only material cannot complete the requested band, the operator may allow shorter/Normal plates from the same selected destination pool to top up an ODC truck. A valid ODC-only load never receives short top-up material.",
        },
        "summary": {
            "selected_so_count": len(selected),
            "eligible_fg_weight": round(eligible_weight, 3),
            "eligible_batches": eligible_batches,
            "truck_loads": 1 if valid else 0,
            "valid_load_found": valid,
            "suggested_do_count": len(suggestions),
            "suggested_do_weight": suggested_weight,
            "requested_truck_capacity_t": nominal,
            "allowed_min_tons": band_min,
            "allowed_max_tons": band_max,
            "unselected_eligible_weight": round(_as_float(quick_meta.get("unselected_weight")), 3),
            "selected_live_rows_before_filters": int(quick_meta.get("selected_live_rows_before_filters") or 0),
            "selected_live_weight_before_filters": round(_as_float(quick_meta.get("selected_live_weight_before_filters")), 3),
            "finishing_move_batches": sum(int(x.get("move_count") or 0) for x in suggestions),
            "finishing_move_weight": round(sum(_as_float(x.get("move_weight")) for x in suggestions), 3),
            "odc_short_topup_enabled": bool(allow_short_with_odc),
            "odc_short_topup_used": any(bool(x.get("odc_short_topup_used")) for x in suggestions),
        },
        "suggestions": suggestions,
        "incomplete": [],
        "created": created,
    }


def _plan_manual_reserved_batch_ids(db_path: str, plan_id: int) -> set[str]:
    """Exact material identities committed by active Created DOs cannot be offered again.

    Use the same Created-DO-only reservation authority as Quick Dispatch so the uploaded-plan
    manual truck builder cannot inherit either historical Frozen-plan reservations or the old
    Batch-text collision problem.  ``plan_id`` remains in the signature for compatibility.
    """
    del plan_id
    return set(_quick_so_reserved_batch_ids(db_path))


def _build_plan_truck_options_payload(
    db_path: str,
    plan_id: int,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
) -> Dict[str, Any]:
    plan = _load_plan(db_path, plan_id)
    if not plan:
        raise ValueError("Dispatch plan was not found.")
    if _clean(plan.get("status")).upper() in {"SUPERSEDED", "CANCELLED"}:
        raise ValueError("Open the active Dispatch plan version to build a truck load.")
    rows = _load_plan_rows(db_path, plan_id)
    assigned_bins = dispatch_core._get_dispatch_assigned_bins(get_active_bin_entries)
    pool = plan_engine.build_user_selected_plan_pool(
        rows,
        assigned_bins,
        reserved_batch_ids=_plan_manual_reserved_batch_ids(db_path, plan_id),
    )
    return {
        "ok": True,
        "version": DISPATCH_PAGE_VERSION,
        "plan_id": plan_id,
        "plan_version": int(plan.get("version") or 0),
        "loading_date": _clean(plan.get("loading_date")),
        "option_count": int(pool.get("plan_so_count") or 0),
        "eligible_option_count": int(pool.get("eligible_so_count") or 0),
        "options": pool.get("options") or [],
        "created": _load_created_orders(db_path, plan_id=plan_id),
    }


def _build_plan_user_truck_payload(
    app: Any,
    db_path: str,
    plan_id: int,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
    zones_provider: Callable[[], List[dict]],
    selected_so_numbers: List[str],
    requested_capacity: Any,
    selected_customer_keys: Any = "",
    allow_short_with_odc: bool = False,
) -> Dict[str, Any]:
    del app
    customer_keys = _quick_customer_keys(selected_customer_keys)
    plan = _load_plan(db_path, plan_id)
    if not plan:
        raise ValueError("Dispatch plan was not found.")
    status = _clean(plan.get("status")).upper()
    if status in {"SUPERSEDED", "CANCELLED"}:
        raise ValueError("Open the active Dispatch plan version to build a truck load.")
    selected = _quick_so_numbers(selected_so_numbers)
    if not selected:
        raise ValueError("Select at least one SO No from the uploaded plan.")
    nominal = dispatch_core.normalize_requested_truck_capacity(requested_capacity)
    band_min, band_max = dispatch_core.requested_truck_band(nominal)
    rows = _load_plan_rows(db_path, plan_id)
    plan_so_set = {dispatch_core._norm_so_no(x.get("so_no")) for x in rows if dispatch_core._norm_so_no(x.get("so_no"))}
    invalid = [x for x in selected if x not in plan_so_set]
    if invalid:
        raise ValueError("Selected SO No is not part of this uploaded plan: " + ", ".join(invalid[:8]))

    assigned_bins = dispatch_core._get_dispatch_assigned_bins(get_active_bin_entries)
    zones = zones_provider() if zones_provider else []
    pool = plan_engine.build_user_selected_plan_pool(
        rows,
        assigned_bins,
        selected_so_numbers=selected,
        reserved_batch_ids=_plan_manual_reserved_batch_ids(db_path, plan_id),
    )
    core_payload = dispatch_core.build_user_selected_truck_from_items(
        pool.get("eligible_items") or [],
        zones,
        selected,
        nominal,
        selected_customer_key=customer_keys,
        allow_short_with_odc=bool(allow_short_with_odc),
    )
    enriched = _enrich_dispatch_payload(core_payload, assigned_bins, zones)
    created = _load_created_orders(db_path, plan_id=plan_id)
    suggestions: List[dict] = []
    next_number = len(created) + 1
    for raw in enriched.get("units") or []:
        if not raw.get("is_full_truck_load"):
            continue
        lot = dict(raw)
        lot["manual_plan_dispatch"] = True
        lot["user_selected_dispatch"] = True
        lot["selected_so_numbers"] = selected
        lot["selected_customer_keys"] = customer_keys
        lot["selected_customer_key"] = customer_keys[0] if len(customer_keys) == 1 else ""
        lot["odc_short_topup_enabled"] = bool(allow_short_with_odc)
        lot["requested_truck_capacity_t"] = nominal
        lot["allowed_min_tons"] = band_min
        lot["allowed_max_tons"] = band_max
        lot["plan_id"] = int(plan_id)
        lot["plan_version"] = int(plan.get("version") or 0)
        lot["loading_date"] = _clean(plan.get("loading_date"))
        lot["do_key"] = f"plan-{plan_id}-manual-" + _stable_do_key(lot)
        label = f"PDO-{next_number:02d}"
        lot["load_id"] = label
        lot["delivery_order_id"] = label
        lot["display_do_id"] = label
        suggestions.append(lot)
        break

    eligible_weight = round(_as_float(pool.get("eligible_weight_t")), 3)
    eligible_batches = int(pool.get("eligible_batches") or 0)
    return {
        "ok": True,
        "version": DISPATCH_PAGE_VERSION,
        "mode": "PLAN_USER_TRUCK",
        "plan_id": plan_id,
        "plan_version": int(plan.get("version") or 0),
        "loading_date": _clean(plan.get("loading_date")),
        "selected_so_numbers": selected,
        "selected_customer_keys": customer_keys,
        "selected_customer_key": customer_keys[0] if len(customer_keys) == 1 else "",
        "requested_truck_capacity_t": nominal,
        "allowed_min_tons": band_min,
        "allowed_max_tons": band_max,
        "summary": {
            "selected_so_count": len(selected),
            "eligible_fg_weight": eligible_weight,
            "eligible_batches": eligible_batches,
            "truck_loads": len(suggestions),
            "valid_load_found": bool(suggestions),
            "suggested_do_count": len(suggestions),
            "suggested_do_weight": round(sum(_as_float(x.get("total_weight")) for x in suggestions), 3),
            "requested_truck_capacity_t": nominal,
            "allowed_min_tons": band_min,
            "allowed_max_tons": band_max,
            "odc_short_topup_enabled": bool(allow_short_with_odc),
            "odc_short_topup_used": any(bool(x.get("odc_short_topup_used")) for x in suggestions),
        },
        "suggestions": suggestions,
        "created": created,
    }


# -----------------------------------------------------------------------------
# Flask registration
# -----------------------------------------------------------------------------

def _dispatch_read_signature(db_path: str, plan_id: int) -> Tuple[Any, ...]:
    with _PLAN_DB_LOCK, _db_connect(db_path) as con:
        row = con.execute("""
            SELECT p.version,p.status,COALESCE(p.confirmed_at,''),COALESCE(p.superseded_at,''),
                   s.n,s.changed,c.n,c.changed,h.n,h.max_id,h.changed
            FROM (SELECT 1) one
            LEFT JOIN dispatch_plans p ON p.id=?
            CROSS JOIN (SELECT COUNT(*) AS n,COALESCE(MAX(updated_at),'') AS changed
                        FROM dispatch_suggested_orders WHERE plan_id=?) s
            CROSS JOIN (SELECT COUNT(*) AS n,COALESCE(MAX(created_at),'') AS changed
                        FROM dispatch_created_orders) c
            CROSS JOIN (SELECT COUNT(*) AS n,COALESCE(MAX(id),0) AS max_id,
                               COALESCE(MAX(uploaded_at),'') AS changed FROM dispatch_plans) h
        """, (plan_id, plan_id)).fetchone()
    return (
        plan_id, int(row[0] or 0), str(row[1] or ''), str(row[2] or ''), str(row[3] or ''),
        int(row[4] or 0), str(row[5] or ''), int(row[6] or 0), str(row[7] or ''),
        int(row[8] or 0), int(row[9] or 0), str(row[10] or ''), yard_google_sheets.get_source_version(),
    )


def register_dispatch_page(
    app: Any,
    *,
    get_active_bin_entries: Callable[[], Dict[str, List[dict]]],
    zones_provider: Callable[[], List[dict]],
):
    """Register the dated Finishing-plan-driven Dispatch workflow."""
    db_path = _created_db_path(app)
    _ensure_dispatch_schema(db_path)
    _quick_catalog_lock = threading.Lock()
    _quick_catalog_cache = {"bins": None, "rows": None, "reserved": None, "options": None}

    def _quick_so_catalog(reserved):
        try:
            canonical = dispatch_core.get_active_bin_entries_from_google_sheet()
        except Exception:
            canonical = None
        if not canonical:
            # The fallback may include local edits independent of source_version.
            return dispatch_core.build_quick_so_catalog(
                dispatch_core._get_dispatch_assigned_bins(get_active_bin_entries),
                reserved_batch_ids=reserved)
        raw_rows = dispatch_core._fetch_google_sheet_rows()
        reserved_key = frozenset(reserved)
        with _quick_catalog_lock:
            if (_quick_catalog_cache["bins"] is canonical
                    and _quick_catalog_cache["rows"] is raw_rows
                    and _quick_catalog_cache["reserved"] == reserved_key):
                options = _quick_catalog_cache["options"]
            else:
                # build_quick_so_catalog copies before annotating physical rows.
                options = dispatch_core.build_quick_so_catalog(
                    canonical, reserved_batch_ids=reserved)
                _quick_catalog_cache.update(bins=canonical, rows=raw_rows,
                                           reserved=reserved_key, options=options)
        return copy.deepcopy(options)

    @app.get("/dispatch", endpoint="dispatch_page")
    def dispatch_page():
        return render_template("dispatch.html")

    @app.get("/api/dispatch/quick-so/options")
    def dispatch_quick_so_options():
        try:
            if _clean(request.args.get("refresh", "0")) in {"1", "true", "yes"}:
                try:
                    dispatch_core.force_refresh_sheet_cache()
                except Exception:
                    pass
            options = _quick_so_catalog(_quick_so_reserved_batch_ids(db_path))
            return jsonify({
                "ok": True,
                "version": DISPATCH_PAGE_VERSION,
                "source_version": yard_google_sheets.get_source_version(),
                "allowed_pdtypes": ["CTL Plate", "Plate"],
                "fg_only": True,
                "option_count": len(options),
                "eligible_option_count": sum(1 for x in options if bool(x.get("eligible"))),
                "options": options,
                "created": _load_quick_created_orders(db_path),
            })
        except Exception:
            app.logger.exception("Quick SO option load failed")
            return jsonify(_public_error("Unable to load live SO numbers from the Google Sheet.")), 500

    @app.get("/api/dispatch/reserved-batches")
    def dispatch_reserved_batches():
        try:
            so_no = dispatch_core._norm_so_no(request.args.get("so_no"))
            if not so_no:
                return jsonify(_public_error("SO No is required to view reserved batches.")), 400
            if _clean(request.args.get("refresh", "0")).lower() in {"1", "true", "yes"}:
                try:
                    dispatch_core.force_refresh_sheet_cache()
                except Exception:
                    pass
            return jsonify(_reserved_batch_release_payload(db_path, so_no=so_no))
        except Exception:
            app.logger.exception("Reserved-batch list failed")
            return jsonify(_public_error("Unable to check reserved batches against the live Google Sheet.")), 500

    @app.post("/api/dispatch/reserved-batches/release")
    def dispatch_release_reserved_batches():
        try:
            body = request.get_json(silent=True) or {}
            so_no = dispatch_core._norm_so_no(body.get("so_no"))
            if not so_no:
                return jsonify(_public_error("SO No is required to release reserved batches.")), 400
            try:
                dispatch_core.force_refresh_sheet_cache()
            except Exception:
                pass
            result = _release_reserved_batches(
                db_path,
                body.get("reservations") or [],
                so_no=so_no,
                release_reason=_clean(body.get("reason")) or "Manual release from Reserved Batches",
            )
            with _dispatch_read_cache_lock:
                _dispatch_read_cache.clear()
            return jsonify(result)
        except ValueError as exc:
            message = str(exc)
            status = 400 if message.startswith("Select at least one") else 409
            return jsonify(_public_error(message)), status
        except Exception:
            app.logger.exception("Reserved-batch release failed")
            return jsonify(_public_error("Unable to release the selected reserved batches.")), 500

    @app.post("/api/dispatch/quick-so/optimize")
    def dispatch_quick_so_optimize():
        try:
            body = request.get_json(silent=True) or {}
            selected = _quick_so_numbers(body.get("so_numbers") or [])
            if not selected:
                return jsonify(_public_error("Select at least one SO No.")), 400
            requested_capacity = dispatch_core.normalize_requested_truck_capacity(body.get("target_weight", body.get("truck_capacity")))
            customer_keys = _quick_customer_keys(body.get("customer_keys") or body.get("customer_key"))
            if not customer_keys:
                return jsonify(_public_error("Select at least one customer first.")), 400
            allow_short_with_odc = _as_bool(body.get("allow_short_with_odc"))
            return jsonify(_build_quick_so_payload(
                app, db_path, get_active_bin_entries, zones_provider, selected, requested_capacity, customer_keys,
                allow_short_with_odc=allow_short_with_odc,
            ))
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Quick SO optimization failed")
            return jsonify(_public_error("Unable to optimize the selected SO material right now.")), 500

    @app.post("/api/dispatch/quick-so/created")
    def dispatch_quick_so_created():
        try:
            body = request.get_json(silent=True) or {}
            do_key = _clean(body.get("do_key"))
            if not do_key:
                return jsonify(_public_error("Quick SO Delivery Order reference is required.")), 400
            vehicle_number = _normalise_vehicle_number(body.get("vehicle_number"))
            existing = _load_created_order(db_path, do_key)
            if existing and not int(existing.get("is_restored") or 0):
                existing = _ensure_created_pdf_available(app, db_path, do_key, existing)
                return jsonify({"ok": True, **existing})

            selected = _quick_so_numbers(body.get("so_numbers") or [])
            if not selected:
                return jsonify(_public_error("The selected SO list is missing. Re-select the SO and optimize again.")), 400
            requested_capacity = dispatch_core.normalize_requested_truck_capacity(body.get("target_weight", body.get("truck_capacity")))
            customer_keys = _quick_customer_keys(body.get("customer_keys") or body.get("customer_key"))
            if not customer_keys:
                return jsonify(_public_error("The selected customer list is missing. Re-select the customer(s) and optimize again.")), 400
            allow_short_with_odc = _as_bool(body.get("allow_short_with_odc"))
            payload = _build_quick_so_payload(
                app, db_path, get_active_bin_entries, zones_provider, selected, requested_capacity, customer_keys,
                allow_short_with_odc=allow_short_with_odc,
            )
            lot = next((x for x in payload.get("suggestions") or [] if _clean(x.get("do_key")) == do_key), None)
            if not lot:
                return jsonify(_public_error("Live yard material changed after optimization. Re-run the selected SO optimizer before creating the DO.")), 409

            lot = dict(lot)
            lot["vehicle_number"] = vehicle_number
            lot["loading_date"] = _clean(lot.get("loading_date")) or _now_ist().date().isoformat()
            record = _save_created_order(db_path, do_key, lot, vehicle_number)
            _audit(db_path, None, "QUICK_SO_DO_CREATED", {
                "do_key": do_key,
                "display_do_id": lot.get("delivery_order_id"),
                "vehicle_number": vehicle_number,
                "so_numbers": selected,
                "requested_truck_capacity_t": requested_capacity,
                "selected_customer_keys": customer_keys,
                "allow_short_with_odc": allow_short_with_odc,
            })
            if record.get("whatsapp_status") != "SENT":
                record = _send_created_whatsapp(app, db_path, do_key, force=False)
            record = _ensure_created_pdf_available(app, db_path, do_key, record)
            return jsonify({"ok": True, **record})
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Quick SO Created-DO save failed")
            return jsonify(_public_error("Unable to create this Quick SO Delivery Order.")), 500

    @app.get("/api/dispatch/plans/<int:plan_id>/truck-options")
    def dispatch_plan_truck_options(plan_id: int):
        try:
            if _clean(request.args.get("refresh", "0")) in {"1", "true", "yes"}:
                try:
                    dispatch_core.force_refresh_sheet_cache()
                except Exception:
                    pass
            return jsonify(_build_plan_truck_options_payload(db_path, plan_id, get_active_bin_entries))
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Uploaded-plan truck SO option load failed")
            return jsonify(_public_error("Unable to load SO numbers for this uploaded plan.")), 500

    @app.post("/api/dispatch/plans/<int:plan_id>/truck-optimize")
    def dispatch_plan_truck_optimize(plan_id: int):
        try:
            body = request.get_json(silent=True) or {}
            selected = _quick_so_numbers(body.get("so_numbers") or [])
            requested_capacity = dispatch_core.normalize_requested_truck_capacity(body.get("target_weight", body.get("truck_capacity")))
            customer_keys = _quick_customer_keys(body.get("customer_keys") or body.get("customer_key"))
            if not customer_keys:
                return jsonify(_public_error("Select at least one customer first.")), 400
            allow_short_with_odc = _as_bool(body.get("allow_short_with_odc"))
            return jsonify(_build_plan_user_truck_payload(
                app, db_path, plan_id, get_active_bin_entries, zones_provider, selected, requested_capacity, customer_keys,
                allow_short_with_odc=allow_short_with_odc,
            ))
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Uploaded-plan user truck optimization failed")
            return jsonify(_public_error("Unable to optimize the selected plan SO material right now.")), 500

    @app.post("/api/dispatch/plans/<int:plan_id>/truck-created")
    def dispatch_plan_truck_created(plan_id: int):
        try:
            body = request.get_json(silent=True) or {}
            do_key = _clean(body.get("do_key"))
            if not do_key:
                return jsonify(_public_error("Delivery Order reference is required.")), 400
            vehicle_number = _normalise_vehicle_number(body.get("vehicle_number"))
            existing = _load_created_order(db_path, do_key)
            if existing and not int(existing.get("is_restored") or 0):
                existing = _ensure_created_pdf_available(app, db_path, do_key, existing)
                return jsonify({"ok": True, **existing})

            selected = _quick_so_numbers(body.get("so_numbers") or [])
            requested_capacity = dispatch_core.normalize_requested_truck_capacity(body.get("target_weight", body.get("truck_capacity")))
            customer_keys = _quick_customer_keys(body.get("customer_keys") or body.get("customer_key"))
            if not customer_keys:
                return jsonify(_public_error("The selected customer list is missing. Re-select the customer(s) and optimize again.")), 400
            allow_short_with_odc = _as_bool(body.get("allow_short_with_odc"))
            payload = _build_plan_user_truck_payload(
                app, db_path, plan_id, get_active_bin_entries, zones_provider, selected, requested_capacity, customer_keys,
                allow_short_with_odc=allow_short_with_odc,
            )
            lot = next((x for x in payload.get("suggestions") or [] if _clean(x.get("do_key")) == do_key), None)
            if not lot:
                return jsonify(_public_error("Live yard material changed after optimization. Re-run the selected plan SO optimizer before creating the DO.")), 409
            lot = dict(lot)
            lot["vehicle_number"] = vehicle_number
            record = _save_created_order(db_path, do_key, lot, vehicle_number)
            _audit(db_path, plan_id, "PLAN_USER_TRUCK_DO_CREATED", {
                "do_key": do_key,
                "display_do_id": lot.get("delivery_order_id"),
                "vehicle_number": vehicle_number,
                "so_numbers": selected,
                "requested_truck_capacity_t": requested_capacity,
                "selected_customer_keys": customer_keys,
                "allow_short_with_odc": allow_short_with_odc,
            })
            if record.get("whatsapp_status") != "SENT":
                record = _send_created_whatsapp(app, db_path, do_key, force=False)
            record = _ensure_created_pdf_available(app, db_path, do_key, record)
            return jsonify({"ok": True, **record})
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Uploaded-plan user truck Created-DO save failed")
            return jsonify(_public_error("Unable to create this uploaded-plan Delivery Order.")), 500

    @app.get("/api/dispatch")
    def dispatch_api():
        try:
            loading_date = _clean(request.args.get("date"))
            plan_id_raw = _clean(request.args.get("plan_id"))
            plan_id = int(plan_id_raw) if plan_id_raw.isdigit() else _default_plan_id(db_path, loading_date)
            if not plan_id:
                return jsonify({
                    "ok": True, "version": DISPATCH_PAGE_VERSION, "no_plan": True, "plan": None,
                    "summary": {}, "reconciliation": {"rows": [], "summary": {}}, "suggestions": [],
                    "incomplete": [], "wip_opportunities": [], "created": {}, "legacy_created": _load_legacy_created_orders(db_path), "history": _list_plans(db_path),
                    "message": "No dispatch plan exists for this date. Upload the Finishing dispatch plan to generate date-specific DO suggestions.",
                })
            plan = _load_plan(db_path, plan_id)
            refresh = _clean(request.args.get("refresh", "0")) not in {"0", "false", "no"}
            if plan and plan.get("status") == "DRAFT" and refresh:
                payload = _rebuild_draft_plan(app, db_path, plan_id, get_active_bin_entries, zones_provider)
                return jsonify(payload)

            # DRAFT payloads are fully persisted and do not perform live-bin warning
            # checks, so they are safe to cache by dispatch/source state. Frozen and
            # superseded plans intentionally keep their live-bin validation so local
            # operator moves are reflected immediately.
            if plan and plan.get("status") == "DRAFT":
                read_key = _dispatch_read_signature(db_path, plan_id)
                with _dispatch_read_cache_lock:
                    cached = _dispatch_read_cache.get(read_key)
                if cached is not None:
                    return jsonify(copy.deepcopy(cached))
                payload = _load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=False)
                cached_payload = copy.deepcopy(payload)
                with _dispatch_read_cache_lock:
                    _dispatch_read_cache.clear()
                    _dispatch_read_cache[read_key] = cached_payload
                return jsonify(payload)

            payload = _load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=True)
            return jsonify(payload)
        except Exception:
            app.logger.exception("Dispatch dated-plan load failed")
            return jsonify(_public_error("Unable to load the selected Dispatch plan. Please refresh or try Reconcile again.")), 500

    @app.get("/api/dispatch/plans")
    def dispatch_plans_list():
        try:
            return jsonify({"ok": True, "plans": _list_plans(db_path)})
        except Exception:
            app.logger.exception("Dispatch plan history load failed")
            return jsonify(_public_error("Unable to load Dispatch plan history.")), 500

    @app.post("/api/dispatch/plans")
    def dispatch_plan_upload():
        temp_path = ""
        try:
            loading_date = _parse_loading_date(request.form.get("loading_date"))
            upload = request.files.get("file")
            if upload is None or not _clean(upload.filename):
                return jsonify(_public_error("Choose an Excel or CSV Finishing plan before uploading.")), 400
            original = _safe_upload_name(upload.filename)
            ext = os.path.splitext(original)[1].lower()
            if ext not in plan_engine.SUPPORTED_EXTENSIONS:
                return jsonify(_public_error("Unsupported plan file. Please upload .xlsx or .csv.")), 400
            plan_dir = _plan_storage_dir(app)
            temp_path = os.path.join(plan_dir, f".upload_{os.getpid()}_{threading.get_ident()}_{os.urandom(6).hex()}{ext}")
            upload.save(temp_path)
            parsed = plan_engine.parse_plan_file(temp_path, original)

            # Determine the next version before naming the permanent audit copy.
            with _PLAN_DB_LOCK, _db_connect(db_path) as con:
                dup = con.execute("SELECT id,version FROM dispatch_plans WHERE loading_date=? AND file_hash=? ORDER BY version DESC LIMIT 1", (loading_date, parsed["file_hash"])).fetchone()
                if dup:
                    return jsonify(_public_error(f"This exact plan has already been uploaded for {loading_date} as Version {dup['version']}.")), 409
                prev = con.execute("SELECT MAX(version) FROM dispatch_plans WHERE loading_date=?", (loading_date,)).fetchone()
                next_version = int(prev[0] or 0) + 1
            stored = f"{loading_date}_v{next_version}_{parsed['file_hash'][:12]}{ext}"
            final_path = os.path.join(plan_dir, stored)
            os.replace(temp_path, final_path); temp_path = ""
            plan_id = _insert_plan(db_path, loading_date=loading_date, parsed=parsed, original_filename=original, stored_filename=stored)
            try:
                payload = _rebuild_draft_plan(app, db_path, plan_id, get_active_bin_entries, zones_provider)
                payload["upload_stats"] = parsed.get("stats") or {}
                return jsonify(payload), 201
            except Exception:
                app.logger.exception("Dispatch plan uploaded but initial reconciliation failed for plan %s", plan_id)
                return jsonify({"ok": False, "plan_id": plan_id, "error": "Plan uploaded successfully, but live yard material could not be checked. Use Reconcile when the live Google Sheet is available."}), 503
        except FileExistsError as exc:
            return jsonify(_public_error(str(exc))), 409
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Dispatch plan upload failed")
            return jsonify(_public_error("Unable to read or save the uploaded plan.")), 500
        finally:
            if temp_path:
                try: Path(temp_path).unlink(missing_ok=True)
                except Exception: pass

    @app.get("/api/dispatch/plans/<int:plan_id>")
    def dispatch_plan_detail(plan_id: int):
        try:
            plan = _load_plan(db_path, plan_id)
            if not plan:
                return jsonify(_public_error("Dispatch plan was not found.")), 404
            refresh = _clean(request.args.get("refresh", "0")) in {"1", "true", "yes"}
            if refresh and plan.get("status") == "DRAFT":
                return jsonify(_rebuild_draft_plan(app, db_path, plan_id, get_active_bin_entries, zones_provider))
            return jsonify(_load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=True))
        except Exception:
            app.logger.exception("Dispatch plan detail failed")
            return jsonify(_public_error("Unable to load this Dispatch plan.")), 500

    @app.post("/api/dispatch/plans/<int:plan_id>/reconcile")
    def dispatch_plan_reconcile(plan_id: int):
        try:
            plan = _load_plan(db_path, plan_id)
            if not plan:
                return jsonify(_public_error("Dispatch plan was not found.")), 404

            # A manual Recheck must remain available even after the preparation plan has
            # been sent/frozen. For a Draft plan we rebuild suggestions as before. For a
            # Frozen plan we keep the frozen batch selection untouched and only compare
            # those frozen batches with the latest live-yard feed so any movement/status
            # change is surfaced through live_status_warnings.
            try:
                dispatch_core.force_refresh_sheet_cache()
            except Exception:
                pass

            status = _clean(plan.get("status")).upper()
            if status == "DRAFT":
                return jsonify(_rebuild_draft_plan(app, db_path, plan_id, get_active_bin_entries, zones_provider))
            if status == "FROZEN":
                payload = _load_plan_payload(
                    app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=True
                )
                _audit(db_path, plan_id, "FROZEN_PLAN_LIVE_RECHECK", {
                    "live_warning_count": int(payload.get("live_warning_count") or 0),
                })
                return jsonify(payload)
            if status == "SUPERSEDED":
                return jsonify(_public_error("This plan version has been superseded. Open the active version to Recheck Live Yard.")), 409
            if status == "CANCELLED":
                return jsonify(_public_error("This plan version is cancelled.")), 409
            return jsonify(_public_error("This plan cannot be rechecked in its current status.")), 409
        except Exception:
            app.logger.exception("Dispatch plan reconciliation failed")
            return jsonify(_public_error("Unable to reconcile the plan with the live Google Sheet.")), 500

    @app.post("/api/dispatch/plans/<int:plan_id>/confirm")
    def dispatch_plan_confirm(plan_id: int):
        try:
            plan = _load_plan(db_path, plan_id)
            if not plan:
                return jsonify(_public_error("Dispatch plan was not found.")), 404

            status = _clean(plan.get("status")).upper()
            resend = status == "FROZEN"
            if status == "DRAFT":
                _rebuild_draft_plan(app, db_path, plan_id, get_active_bin_entries, zones_provider)
                _freeze_plan(db_path, plan_id)
            elif status != "FROZEN":
                return jsonify(_public_error("Only the active Draft or Frozen plan can be sent to Finishing.")), 409

            # First send keeps the existing duplicate protection. Once the plan is frozen,
            # every deliberate user send is a real resend and must go through the gateway,
            # even when the previous attempt was already SENT.
            _send_preparation_whatsapp(app, db_path, plan_id, force=resend)
            return jsonify(_load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=True))
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Dispatch plan confirmation failed")
            return jsonify(_public_error("The plan was saved, but the preparation notification could not be completed. Use Retry Preparation WhatsApp.")), 500

    @app.post("/api/dispatch/plans/<int:plan_id>/whatsapp-retry")
    def dispatch_plan_whatsapp_retry(plan_id: int):
        try:
            plan = _load_plan(db_path, plan_id)
            if not plan:
                return jsonify(_public_error("Dispatch plan was not found.")), 404
            if plan.get("status") not in {"FROZEN", "SUPERSEDED"}:
                return jsonify(_public_error("Freeze the preparation plan before sending it to Finishing.")), 409
            _send_preparation_whatsapp(app, db_path, plan_id, force=True)
            return jsonify(_load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=True))
        except Exception:
            app.logger.exception("Dispatch preparation WhatsApp retry failed")
            return jsonify(_public_error("Unable to retry the preparation WhatsApp.")), 500

    @app.get("/dispatch/whatsapp-attachment/<filename>")
    def dispatch_whatsapp_attachment(filename: str):
        return send_from_directory(_attachment_dir(app), os.path.basename(filename), max_age=0)

    @app.get("/api/dispatch/created")
    def dispatch_created_list():
        try:
            loading_date = _clean(request.args.get("date")) or None
            plan_id_raw = _clean(request.args.get("plan_id"))
            plan_id = int(plan_id_raw) if plan_id_raw.isdigit() else None
            return jsonify({"ok": True, "created": _load_created_orders(db_path, loading_date=loading_date, plan_id=plan_id)})
        except Exception:
            app.logger.exception("Dispatch Created-DO list failed")
            return jsonify(_public_error("Unable to load Created Delivery Orders.")), 500

    @app.post("/api/dispatch/created")
    def dispatch_created_save():
        try:
            body = request.get_json(silent=True) or {}
            do_key = _clean(body.get("do_key"))
            if not do_key:
                return jsonify(_public_error("Delivery Order reference is required.")), 400
            vehicle_number = _normalise_vehicle_number(body.get("vehicle_number"))
            existing = _load_created_order(db_path, do_key)
            if existing and not int(existing.get("is_restored") or 0):
                existing = _ensure_created_pdf_available(app, db_path, do_key, existing)
                return jsonify({"ok": True, **existing})
            suggestion = _load_suggestion_by_key(db_path, do_key)
            if not suggestion or not int(suggestion.get("is_full") or 0):
                return jsonify(_public_error("This Suggested DO is no longer available.")), 404
            plan = _load_plan(db_path, int(suggestion.get("plan_id") or 0))
            if not plan:
                return jsonify(_public_error("The Dispatch plan for this DO was not found.")), 404
            if plan.get("status") == "SUPERSEDED":
                return jsonify(_public_error("This plan version has been superseded. Use the active plan version.")), 409
            if plan.get("status") != "FROZEN" or suggestion.get("status") not in {"FROZEN", "RESTORED"}:
                return jsonify(_public_error("Send and freeze the preparation plan before marking a Suggested DO as Created.")), 409
            lot = dict(suggestion.get("lot") or {})
            lot["do_key"] = do_key
            lot["plan_id"] = int(plan["id"])
            lot["plan_version"] = int(plan["version"])
            lot["loading_date"] = _clean(plan["loading_date"])
            lot["vehicle_number"] = vehicle_number
            lot["delivery_order_id"] = _clean(suggestion.get("display_do_id")) or _clean(lot.get("delivery_order_id"))
            lot["display_do_id"] = lot["delivery_order_id"]
            record = _save_created_order(db_path, do_key, lot, vehicle_number)
            _audit(db_path, int(plan["id"]), "DO_CREATED", {"do_key": do_key, "display_do_id": lot["delivery_order_id"], "vehicle_number": vehicle_number})
            if record.get("whatsapp_status") != "SENT":
                record = _send_created_whatsapp(app, db_path, do_key, force=False)
            # Printing depends only on the canonical PDF, never on the WhatsApp outcome.  The
            # response keeps attachment_filename / attachment_url for the browser print step.
            record = _ensure_created_pdf_available(app, db_path, do_key, record)
            return jsonify({"ok": True, **record})
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 400
        except Exception:
            app.logger.exception("Dispatch Created-DO save failed")
            return jsonify(_public_error("Unable to create this Delivery Order.")), 500

    @app.post("/api/dispatch/created/<do_key>/whatsapp-retry")
    def dispatch_created_retry(do_key: str):
        try:
            record = _load_created_order(db_path, _clean(do_key))
            if not record or int(record.get("is_restored") or 0):
                return jsonify(_public_error("Created DO was not found.")), 404
            updated = _send_created_whatsapp(app, db_path, _clean(do_key), force=True)
            return jsonify({"ok": True, **updated})
        except Exception:
            app.logger.exception("Dispatch Created-DO WhatsApp retry failed")
            return jsonify(_public_error("Unable to retry WhatsApp for this Created DO.")), 500

    @app.delete("/api/dispatch/created/<do_key>")
    def dispatch_created_restore(do_key: str):
        try:
            result = _restore_created_order(db_path, _clean(do_key))
            return jsonify({"ok": True, **result})
        except ValueError as exc:
            return jsonify(_public_error(str(exc))), 404
        except Exception:
            app.logger.exception("Dispatch Created-DO restore failed")
            return jsonify(_public_error("Unable to restore this Delivery Order.")), 500

    def prewarm_dispatch():
        plan_id = _default_plan_id(db_path, "")
        if not plan_id:
            return None
        plan = _load_plan(db_path, plan_id)
        if not plan or plan.get("status") != "DRAFT":
            return None
        read_key = _dispatch_read_signature(db_path, plan_id)
        with _dispatch_read_cache_lock:
            if read_key in _dispatch_read_cache:
                return _dispatch_read_cache[read_key]
        payload = _load_plan_payload(app, db_path, plan_id, get_active_bin_entries, zones_provider, check_live=False)
        with _dispatch_read_cache_lock:
            _dispatch_read_cache.clear()
            _dispatch_read_cache[read_key] = copy.deepcopy(payload)
        return payload

    dispatch_api.prewarm = prewarm_dispatch
    return dispatch_api
