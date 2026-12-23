# yard_zone_master.py
#
# NEW 2D YARD MATERIAL-FLOW ZONING  --  PHASE 1 (READ-ONLY PLANNING + VISUALISATION)
#
#   WIP / FINISHING  ->  SEGREGATION  ->  DISPATCH STAGING  ->  LOADING POINT  ->  TRUCK
#
# Only LP3 / LP7 / LP9 / LP11 / LP12 are active dispatch loading points.
#
# ---------------------------------------------------------------------------
# FOUR LAYERS THAT MUST STAY SEPARATE
# ---------------------------------------------------------------------------
#   PHYSICAL LAYOUT   : yard_logic/full_yard_layout.json, ef_grid_layout.json.
#                       Geometry only.  NEVER read-modified by this module.
#         !=
#   FUNCTIONAL ZONE   : THIS MODULE.  "WHERE does a process happen"
#                       (WIP / Segregation / Dispatch staging / Coil).
#                       It never says WHO owns a bin.  Joined to the drawing
#                       through the `data-bin` attribute only.
#         !=
#   LIVE MATERIAL     : `plates` table / assigned_bins.  Never touched here.
#         !=
#   FUTURE TRUCK LOT  : Phase 2 (virtual 32/40 T lots, segregation groups,
#                       stack sequence).  Only the SCHEMA is documented in the
#                       JSON (`future_truck_lot_model`); no records are created
#                       or written in Phase 1.
#
# Phase 1 rules:
#   * no writes (no SQLite, no /move, no layout JSON, no Excel at runtime)
#   * the zoning master is generated OFFLINE from Bin_List.xlsx into
#     data/yard_zone_master.json (`python yard_zone_master.py --generate ...`);
#     at runtime only that JSON is read, once, and cached.
#   * every zoning record corresponds to a real Bin_List bin.  Nothing is
#     manufactured by looping column/row ranges.
#   * PRIORITY: 1 protected/special process bin  >  2 active LP anchor  >
#     3 general functional zone.  A protected bin keeps its process identity
#     (bin_type); its functional zone is recorded separately.
from __future__ import annotations

import json
import os
import re
import sys
import threading
from collections import Counter, defaultdict
from datetime import datetime, timezone

from flask import jsonify, session

REVISION = "ZONE-REV-1"
STATUS = "PROPOSED"
ZONE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "yard_zone_master.json")

# --- functional zones -------------------------------------------------------
Z_WIP = "WIP_FINISHING"
Z_SEG = "SEGREGATION"
Z_DISP = "DISPATCH"
Z_COIL = "COIL_PRESERVED"
Z_NONE = "UNCLASSIFIED"

ZONE_LABELS = {
    Z_WIP: "WIP / FINISHING",
    Z_SEG: "SEGREGATION",
    Z_DISP: "DISPATCH STAGING",
    Z_COIL: "COIL / PRESERVED",
    Z_NONE: "UNCLASSIFIED",
}

# --- loading points ---------------------------------------------------------
ACTIVE_LPS = ["LP3", "LP7", "LP9", "LP11", "LP12"]
# Retired from dispatch in the NEW zone model only.  Physical LP objects stay
# in the drawing and backend constants elsewhere are deliberately untouched
# until dependent modules are audited.
RETIRED_LPS = {
    "LP1": "RETIRED FROM DISPATCH / WIP AREA",
    "LP2": "RETIRED FROM DISPATCH / SEGREGATION AREA",
    "LP4": "RETIRED FROM DISPATCH / WORKING AREA",
}

LP_ANCHORS = {
    "LP3": ["EF61C", "EF61D"],
    "LP7": ["DE66D", "DE67D"],
    "LP9": ["AC66E", "AC66F", "AC67E", "AC67F"],
    "LP11": ["CTLDE14A", "CTLDE14B", "CTLDE14C", "CTLDE15B", "CTLDE15C", "CTLDE16B",
             "CTLDE16C", "CTLDE16D", "CTLDE17B", "CTLDE17C", "CTLDE17D", "CTLDE17E"],
    "LP12": ["CTLCD14A", "CTLCD14B", "CTLCD14C", "CTLCD15B", "CTLCD15C", "CTLCD16B",
             "CTLCD16C", "CTLCD16D", "CTLCD17B", "CTLCD17C", "CTLCD17D", "CTLCD17E"],
}
ANCHOR_TO_LP = {b: lp for lp, bins in LP_ANCHORS.items() for b in bins}

# --- column-range rules: (first_col, last_col, zone, lp, role) --------------
ZONE_RULES = {
    "EF": [
        (34, 44, Z_WIP, None, "WIP / FINISHING"),
        (45, 54, Z_SEG, None, "SEGREGATION"),
        (55, 67, Z_DISP, "LP3", "LP3 DISPATCH STAGING"),
    ],
    "DE": [
        (34, 44, Z_WIP, None, "WIP / FINISHING"),
        (45, 65, Z_SEG, None, "SEGREGATION / PRE-STAGING"),
        (66, 67, Z_DISP, "LP7", "LP7 FINAL DISPATCH STAGING"),
    ],
    "AC": [
        (37, 47, Z_COIL, None, "COIL / EXISTING PROCESS"),
        (48, 56, Z_WIP, None, "WIP / FINISHING"),
        (57, 61, Z_SEG, None, "SEGREGATION / PRE-STAGING"),
        (62, 67, Z_DISP, "LP9", "LP9 DISPATCH STAGING"),
    ],
    # CD is working / WIP only.  It never receives an LP dispatch territory.
    "CD": [
        (34, 67, Z_WIP, None, "WIP / FINISHING / WORKING"),
    ],
    "CTLDE": [
        (6, 10, Z_WIP, None, "WIP / PROCESS"),
        (11, 13, Z_SEG, None, "SEGREGATION"),
        (14, 17, Z_DISP, "LP11", "LP11 DISPATCH STAGING"),
    ],
    "CTLCD": [
        (6, 10, Z_WIP, None, "WIP / PROCESS"),
        (11, 13, Z_SEG, None, "SEGREGATION"),
        (14, 17, Z_DISP, "LP12", "LP12 DISPATCH STAGING"),
    ],
}
# The LP that a segregation bin ultimately feeds (display only: "Next Stage").
SEG_FEEDS_LP = {"EF": "LP3", "DE": "LP7", "AC": "LP9", "CTLDE": "LP11", "CTLCD": "LP12"}

BAY_GROUPS = ["EF", "DE", "CD", "AC", "CTLDE", "CTLCD"]
_BIN_RE = re.compile(r"^(CTLDE|CTLCD|EF|DE|AC|CD)(\d+)([A-Z])$")

# --- protected / special-process Bin_Type values (PRIORITY 1) ---------------
# FG ("Finished Goods") and "Unused" are ordinary storage bins.  Everything
# else in Bin_List is a process-specific location that must keep its identity.
ORDINARY_TYPES = {"FINISHED GOODS", "UNUSED"}

# Protected types whose process naturally belongs to a WIP / finishing area:
# relationship is "compatible" (recorded, not reported as a conflict).
WIP_COMPATIBLE_TYPES = {
    "LEVELLING BALANCE", "LEVELLING DONE", "WIP STACK", "WIP SPREAD",
    "WIP SHOT BLASTING", "WIP BIN FOR NF-1&2", "WIP CUSTOMER CLEARANCE",
    "HARD PUNCHINE SPREADING AREA", "TRANSFER BED2", "TRANSFER BED3",
    "TRANSFER BED4", "TRIMMING BIN", "TPI INSPECTION", "TPI FINISHED PLATE", "PSFS",
}
COIL_COMPATIBLE_TYPES = {"COIL STACK"}

# Phase 2 reference only -- documented, never written in Phase 1.
TRUCK_RULES = {
    "32T": {"min_t": 31.00, "max_t": 32.00},
    "40T": {"min_exclusive_t": 38.00, "max_t": 40.60},
    "split_batches": False,
    "note": "Preserve existing production dispatch rules; these are reference values only.",
}
FUTURE_TRUCK_LOT_MODEL = {
    "status": "NOT_ACTIVE_PHASE_1",
    "fields": ["truck_lot_id", "customer", "sold_to", "ship_to", "SO", "SO_item", "destination",
               "truck_target_t", "current_weight_t", "status", "segregation_bins", "dispatch_bin",
               "assigned_lp", "plate_batches", "stack_sequence"],
    "lot_states": ["BUILDING", "NEAR_READY", "READY_FOR_STAGING", "STAGED", "LOADING", "LOADED", "CLOSED"],
}
# Capacity protection: percentages intentionally NOT hard-coded (null) until
# capacity validation proves a split.  Adjust here / in the JSON.
CAPACITY_POLICY = {
    "status": "UNVALIDATED_CONFIG",
    "classes": {"ACTIVE": None, "RESERVE": None, "EMERGENCY_REWORK": None},
    "note": "Percentages are configuration values; do not assume 70/20/10 until validated.",
}


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def norm_bin(b) -> str:
    return str(b or "").replace(" ", "").strip().upper()


def parse_bin(b: str):
    m = _BIN_RE.match(norm_bin(b))
    if not m:
        return None
    return m.group(1), int(m.group(2)), m.group(3)


def is_protected_type(bin_type: str) -> bool:
    return str(bin_type or "").strip().upper() not in ORDINARY_TYPES


def _next_stage(prefix: str, zone: str, lp: str | None) -> str:
    if zone == Z_WIP:
        if prefix == "CD":
            return "Segregation (route by thickness: <40 mm EF, >=40 mm AC)"
        return "Segregation"
    if zone == Z_SEG:
        return f"Dispatch staging ({SEG_FEEDS_LP.get(prefix, '-')})"
    if zone == Z_DISP:
        return f"Loading point {lp} -> Truck"
    if zone == Z_COIL:
        return "Existing coil process (unchanged)"
    return "-"


def classify_bin(bin_id: str, bin_type: str) -> dict | None:
    """Return the zoning record for ONE real bin, or None if the id is not parseable."""
    parsed = parse_bin(bin_id)
    if not parsed:
        return None
    prefix, col, _row = parsed
    zone, lp, role = Z_NONE, None, "UNCLASSIFIED (no rule for this column range)"
    for lo, hi, z, l, r in ZONE_RULES.get(prefix, []):
        if lo <= col <= hi:
            zone, lp, role = z, l, r
            break

    btype = str(bin_type or "").strip()
    btype_u = btype.upper()
    protected = is_protected_type(btype)
    is_anchor = norm_bin(bin_id) in ANCHOR_TO_LP
    conflict = None

    if protected:
        if zone == Z_WIP and btype_u in WIP_COMPATIBLE_TYPES:
            pass  # process bin inside a WIP area: preserved, relationship recorded, no conflict
        elif zone == Z_COIL and btype_u in COIL_COMPATIBLE_TYPES:
            pass
        else:
            conflict = {
                "existing_type": btype,
                "proposed_zone": zone,
                "resolution": f"PRESERVE {btype_u}"
                + (" (still LP anchor reference)" if is_anchor else "")
                + ("; exclude from dispatch/segregation capacity" if zone in (Z_SEG, Z_DISP) else ""),
            }

    return {
        "bay": prefix,
        "bin_type": btype,
        "zone": zone,
        "assigned_lp": lp,
        "role": role,
        "is_lp_anchor": is_anchor,
        "protected": protected,
        "conflict": conflict,
        "next_stage": _next_stage(prefix, zone, lp),
    }


# ---------------------------------------------------------------------------
# Offline generation from Bin_List.xlsx  (NOT used at runtime)
# ---------------------------------------------------------------------------
def build_from_rows(rows, source_file: str = "Bin_List.xlsx") -> dict:
    """rows: iterable of (bin_id, bin_type).  Only real Bin_List bins are classified."""
    bins, skipped = {}, []
    for bin_id, bin_type in rows:
        b = norm_bin(bin_id)
        if not b:
            continue
        rec = classify_bin(b, bin_type)
        if rec is None:
            skipped.append(b)
            continue
        bins[b] = rec

    anchor_problems = []
    for lp, anchors in LP_ANCHORS.items():
        for a in anchors:
            rec = bins.get(a)
            if rec is None:
                anchor_problems.append({"bin": a, "lp": lp, "issue": "anchor not in Bin_List"})
            elif rec["zone"] != Z_DISP or rec["assigned_lp"] != lp:
                anchor_problems.append({"bin": a, "lp": lp, "issue": f"anchor zone={rec['zone']} lp={rec['assigned_lp']}"})

    return {
        "revision": REVISION,
        "status": STATUS,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_file": source_file,
        "principle": "Zone master defines WHERE a process occurs, never WHO owns a bin. "
                     "Physical layout != functional zone != live material != future truck lot.",
        "active_lps": ACTIVE_LPS,
        "retired_lps": RETIRED_LPS,
        "lp_anchors": LP_ANCHORS,
        "zone_labels": ZONE_LABELS,
        "capacity_policy": CAPACITY_POLICY,
        "truck_rules_reference": TRUCK_RULES,
        "future_truck_lot_model": FUTURE_TRUCK_LOT_MODEL,
        "generation_notes": {"skipped_unparseable_bins": skipped, "anchor_problems": anchor_problems},
        "bins": dict(sorted(bins.items())),
    }


def generate_from_bin_list(xlsx_path: str, out_path: str = ZONE_PATH) -> dict:
    """Offline generator.  Imports openpyxl lazily so the running app never needs it."""
    from openpyxl import load_workbook

    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    it = ws.iter_rows(values_only=True)
    header = [str(c or "").strip().lower() for c in next(it)]
    i_bin, i_type = header.index("bin_id"), header.index("bin_type")
    rows = [(r[i_bin], r[i_type]) for r in it if r and r[i_bin]]
    data = build_from_rows(rows, source_file=os.path.basename(xlsx_path))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return data


# ---------------------------------------------------------------------------
# Runtime: load once, cache, lookup maps, read-only payload
# ---------------------------------------------------------------------------
_lock = threading.Lock()
_cache: dict = {"master": None, "payload_key": None, "payload": None}


def load_zone_master(path: str = ZONE_PATH) -> dict:
    with _lock:
        if _cache["master"] is None:
            with open(path, "r", encoding="utf-8") as f:
                _cache["master"] = json.load(f)
        return _cache["master"]


def lookup_bin(bin_id: str) -> dict | None:
    return (load_zone_master().get("bins") or {}).get(norm_bin(bin_id))


def lp_for_bin(bin_id: str) -> str | None:
    rec = lookup_bin(bin_id)
    return rec.get("assigned_lp") if rec else None


def _summarise(master: dict, layout_bins: set | None) -> dict:
    bins = master.get("bins") or {}
    per_bay = {g: Counter() for g in BAY_GROUPS}
    functional = {g: Counter() for g in BAY_GROUPS}
    lp_stats = {lp: {"dispatch_bins": 0, "anchors": 0, "protected_in_territory": 0, "usable_bins": 0}
                for lp in ACTIVE_LPS}
    conflicts = []

    for b, r in bins.items():
        g = r["bay"]
        # exclusive class so per-bay columns add up to `total`
        if r["zone"] == Z_COIL:
            cls = "coil"
        elif r["protected"]:
            cls = "protected"
        else:
            cls = {Z_WIP: "wip", Z_SEG: "segregation", Z_DISP: "dispatch", Z_NONE: "unclassified"}[r["zone"]]
        per_bay[g]["total"] += 1
        per_bay[g][cls] += 1
        functional[g][r["zone"]] += 1
        if r["zone"] == Z_DISP and r["assigned_lp"] in lp_stats:
            s = lp_stats[r["assigned_lp"]]
            s["dispatch_bins"] += 1
            s["anchors"] += 1 if r["is_lp_anchor"] else 0
            if r["protected"]:
                s["protected_in_territory"] += 1
            else:
                s["usable_bins"] += 1
        if r.get("conflict"):
            conflicts.append({"bin": b, "bay": g, **r["conflict"]})

    cols = ["total", "wip", "segregation", "dispatch", "protected", "coil", "unclassified"]
    zone_counts = {g: {c: per_bay[g].get(c, 0) for c in cols} for g in BAY_GROUPS}
    zone_counts["ALL"] = {c: sum(zone_counts[g][c] for g in BAY_GROUPS) for c in cols}
    functional_counts = {g: dict(functional[g]) for g in BAY_GROUPS}

    diagnostics = {
        "unclassified_bins": sorted(b for b, r in bins.items() if r["zone"] == Z_NONE),
        "anchor_problems": (master.get("generation_notes") or {}).get("anchor_problems", []),
        "bins_not_in_layout": [],
        "layout_bins_not_in_bin_list": [],
    }
    if layout_bins is not None:
        diagnostics["bins_not_in_layout"] = sorted(b for b in bins if b not in layout_bins)
        # Rendered bins in scope of the new zoning that Bin_List does not list.
        # Reported, never classified (no manufactured bins).
        diagnostics["layout_bins_not_in_bin_list"] = sorted(
            b for b in layout_bins if b not in bins and parse_bin(b) is not None
        )
    return {
        "zone_counts": zone_counts,
        "functional_counts": functional_counts,
        "lp_counts": lp_stats,
        "conflicts": sorted(conflicts, key=lambda c: (c["bay"], c["bin"])),
        "diagnostics": diagnostics,
    }


def get_zone_payload(layout_bins_provider=None) -> dict:
    """Read-only /api/yard-zone-master payload.  Computed once and cached."""
    master = load_zone_master()
    if _cache["payload"] is not None:
        return _cache["payload"]
    layout_bins = None
    if layout_bins_provider is not None:
        try:
            layout_bins = {norm_bin(b) for b in layout_bins_provider()}
        except Exception:
            layout_bins = None
    summary = _summarise(master, layout_bins)
    payload = {
        "revision": master.get("revision"),
        "status": master.get("status"),
        "generated_at": master.get("generated_at"),
        "source_file": master.get("source_file"),
        "active_lps": master.get("active_lps"),
        "retired_lps": master.get("retired_lps"),
        "lp_anchors": master.get("lp_anchors"),
        "zone_labels": master.get("zone_labels"),
        "capacity_policy": master.get("capacity_policy"),
        "read_only": True,
        **summary,
        "bins": master.get("bins"),
    }
    with _lock:
        _cache["payload"] = payload
    return payload


def register_yard_zone_routes(app, layout_bins_provider=None):
    """GET /api/yard-zone-master  -- read-only, no DB access, no Excel access."""

    @app.get("/api/yard-zone-master")
    def api_yard_zone_master():
        if not session.get("user_id"):
            return jsonify({"error": "unauthorized"}), 401
        try:
            resp = jsonify(get_zone_payload(layout_bins_provider))
            resp.headers["Cache-Control"] = "private, max-age=300"
            return resp
        except FileNotFoundError:
            return jsonify({"error": "yard_zone_master_missing", "detail": ZONE_PATH}), 404
        except Exception as e:  # never break the Live Yard
            return jsonify({"error": "yard_zone_master_unavailable", "detail": str(e)}), 500

    return {"get_zone_payload": lambda: get_zone_payload(layout_bins_provider), "lookup_bin": lookup_bin}


# ---------------------------------------------------------------------------
# CLI:  python yard_zone_master.py --generate Bin_List.xlsx [out.json]
#       python yard_zone_master.py --validate
# ---------------------------------------------------------------------------
def _print_validation(payload: dict) -> None:
    print(f"{payload['revision']} [{payload['status']}]  source={payload.get('source_file')}")
    cols = ["total", "wip", "segregation", "dispatch", "protected", "coil", "unclassified"]
    print("BAY".ljust(8) + "".join(c[:11].rjust(13) for c in cols))
    for g in BAY_GROUPS + ["ALL"]:
        print(g.ljust(8) + "".join(str(payload["zone_counts"][g][c]).rjust(13) for c in cols))
    print("\nLP  dispatch_bins anchors protected usable")
    for lp, s in payload["lp_counts"].items():
        print(f"{lp:5}{s['dispatch_bins']:>8}{s['anchors']:>9}{s['protected_in_territory']:>10}{s['usable_bins']:>7}")
    print(f"\nconflicts: {len(payload['conflicts'])}")
    d = payload["diagnostics"]
    print(f"unclassified: {len(d['unclassified_bins'])}  not_in_layout: {len(d['bins_not_in_layout'])}"
          f"  layout_not_in_bin_list: {len(d['layout_bins_not_in_bin_list'])}  anchor_problems: {len(d['anchor_problems'])}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--generate" and len(args) >= 2:
        out = args[2] if len(args) > 2 else ZONE_PATH
        data = generate_from_bin_list(args[1], out)
        print(f"Wrote {out}: {len(data['bins'])} bins")
    else:
        _print_validation(get_zone_payload())
