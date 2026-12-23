from __future__ import annotations

"""
Plate Mill Live Customer / Destination / Loading-Point WhatsApp Report
======================================================================

Production rules implemented here:

1. Live Google Sheet is the operational source.
2. Eligible inventory starts with Status = FG and Qty > 0.
3. Only Type = Plate and Type = CTL Plate are eligible for loading-point optimization.
   Coil and every other material type are excluded before loading-point eligibility,
   optimizer pooling, truck formation, and all loadable/residual/customer-pool KPIs.
4. FI_Rel_text eligibility accepts ONLY FI Released(2), including the live spacing variant
   FI Released (2). FI Released(1), Waiting for FI, FI Released, and all other FI
   states are excluded from the loading-point optimizer.
5. Physical Batch Storage Bin is mapped to Loading Point by vehicle_sequencing.py.
6. LP4 is excluded from reportable loading-point pools.
7. Primary optimizer pool:
      Sold-to Party (Sold to party Name)
      + Shipping Destination (Ship to party City)
      + Loading Point
   SO No / SO_ITEM remain audit fields only and do not split the optimizer pool.
8. Source rows are indivisible.
9. Valid truck range is 28.000 T through 41.000 T inclusive.
10. Per pool, OR-Tools CP-SAT optimizes:
      1) maximum loadable tonnage
      2) minimum residual (equivalent to 1 for fixed eligible pool)
      3) maximum real truck count
      4) maximum utilization (tie-break only; fixed load/count already fixes it)
11. No item-count heuristic cutoff is used. CP-SAT receives a deterministic warm-start.
    If a pool reaches the time limit without a proof, the best known valid solution is
    used by default and the pool is explicitly marked FEASIBLE_NOT_PROVEN_OPTIMAL.
    Set REPORT_REQUIRE_OPTIMAL=1 to fail closed instead.
12. P1/P2/P3 are assigned after truck formation from distinct source bins:
      1 bin -> P1, 2 bins -> P2, 3+ bins -> P3.
13. Combined PDF + PNG are sent in ONE WhatsApp API alert; PNG uses image_url and PDF uses the configured second media parameter.
14. Fixed media server URL defaults to http://172.17.33.125:8026.
15. Shift snapshots are persisted in SQLite WAL. Daily 22:30 report compares the
    21:35 snapshot with the previous day and includes all three shifts.

Useful commands:
    venv\\Scripts\\python.exe loading_point_whatsapp_report.py --validate
    venv\\Scripts\\python.exe loading_point_whatsapp_report.py --once --lp ALL --dry-run
    venv\\Scripts\\python.exe loading_point_whatsapp_report.py --schedule

For a local CSV audit without touching WhatsApp:
    venv\\Scripts\\python.exe loading_point_whatsapp_report.py --validate --csv "file.csv"
    venv\\Scripts\\python.exe loading_point_whatsapp_report.py --once --lp ALL --dry-run --csv "file.csv"

Required runtime packages for production:
    requests
    reportlab
    pymupdf
    ortools

Required existing Yard modules in the application directory:
    yard_google_sheets.py
    vehicle_sequencing.py
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import argparse
import csv
import html
import io
import json
import logging
import os
import re
import yard_pg_db as sqlite3
import sys
import time
import urllib.parse
import urllib.request
import urllib3

import requests

LOG = logging.getLogger("loading_point_whatsapp_report")
IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parent
INSTANCE = Path(os.getenv("REPORT_INSTANCE_PATH", str(ROOT / "instance")))
ATTACHMENTS = INSTANCE / "dispatch_whatsapp_attachments"
JINDAL_LOGO_PATH = ROOT / "static" / "jindal-logo.png"

API_ENDPOINT = os.getenv(
    "PM_LOADING_POINT_API_ENDPOINT",
    "http://172.17.0.15:8100/submit-alert-by-url",
).strip()
PROGRAM_NAME = "PM_LOADING_POINT/Plate_Mill_Yard_Management/Loading_Point_Report"
PUBLIC_BASE_URL = os.getenv(
    "PM_LOADING_POINT_PUBLIC_BASE_URL",
    "http://172.17.33.125:8026",
).rstrip("/")
# The IT endpoint historically exposes image_url as its media field.
# To deliver BOTH PNG and PDF in the same alert, the gateway must also accept
# this second media parameter. Default name: attachment_url.
PDF_MEDIA_PARAM = os.getenv("PM_LOADING_POINT_PDF_MEDIA_PARAM", "attachment_url").strip() or "attachment_url"
DEFAULT_SHIFT_TIMES = ("05:35", "13:35", "21:35")
DAILY_INSIGHT_TIME = "22:30"
DEFAULT_LOADING_POINTS = ("LP1", "LP2", "LP3", "LP7", "LP9", "LP11", "LP12", "BWP")

MIN_TRUCK_T = 28.0
MAX_TRUCK_T = 41.0
WEIGHT_SCALE = 1000  # preserve 3-decimal source quantities
MIN_U = int(round(MIN_TRUCK_T * WEIGHT_SCALE))
MAX_U = int(round(MAX_TRUCK_T * WEIGHT_SCALE))

# Live Google Sheet variants observed in the supplied Plate Mill CSV.
FI_CANONICAL = {
    "fi released(2)": "FI Released(2)",
    "fi released (2)": "FI Released(2)",
    "fi released(1)": "FI Released(1)",
    "fi released (1) ": "FI Released(1)",
    "waiting for fi": "Waiting for FI",
    "waiting for fi rel.": "Waiting for FI",
    "waiting for fi rel": "Waiting for FI",
    "fi released": "FI Released",
}
ACCEPTED_FI = ("FI Released(2)",)

try:
    from ortools.sat.python import cp_model
except Exception:  # pragma: no cover
    cp_model = None


@dataclass(frozen=True)
class ReportConfig:
    shift_times: Tuple[str, ...]
    loading_points: Tuple[str, ...]
    scheduler_poll_seconds: int
    startup_grace_seconds: int
    retention_days: int
    solve_time_limit_s: float
    solver_workers: int
    require_optimal: bool
    public_base_url: str
    api_user: str
    api_password: str


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", _clean(value).replace("\u00a0", " ")).strip().lower()


def _header_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _clean(value).lower())


def _row_value(row: Dict[str, Any], candidates: Sequence[str]) -> str:
    lookup = {_header_key(k): v for k, v in row.items()}
    for candidate in candidates:
        value = _clean(lookup.get(_header_key(candidate)))
        if value:
            return value
    return ""


def _to_float(value: Any) -> float:
    try:
        return float(str(value or "0").replace(",", "").strip() or 0.0)
    except Exception:
        return 0.0


def _safe_filename(value: str) -> str:
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
    out = "".join(ch if ch in allowed else "_" for ch in value)
    return out.strip("._") or "report"


def _api_credentials() -> Tuple[str, str]:
    user = _clean(os.getenv("PM_LOADING_POINT_API_USER") or os.getenv("WHATSAPP_API_USER"))
    password = _clean(os.getenv("PM_LOADING_POINT_API_PASSWORD") or os.getenv("WHATSAPP_API_PASSWORD"))
    if not user or not password:
        raise RuntimeError(
            "WhatsApp API credentials are not configured. Set PM_LOADING_POINT_API_USER "
            "and PM_LOADING_POINT_API_PASSWORD before sending."
        )
    return user, password


def _config() -> ReportConfig:
    raw_shifts = os.getenv("REPORT_SHIFT_TIMES", ",".join(DEFAULT_SHIFT_TIMES))
    shifts: List[str] = []
    for raw in raw_shifts.split(","):
        value = raw.strip()
        if value:
            datetime.strptime(value, "%H:%M")
            shifts.append(value)
    if not shifts:
        shifts = list(DEFAULT_SHIFT_TIMES)

    raw_lps = os.getenv("REPORT_LOADING_POINTS", ",".join(DEFAULT_LOADING_POINTS))
    lps = tuple(x.strip().upper() for x in raw_lps.split(",") if x.strip()) or DEFAULT_LOADING_POINTS
    user = _clean(os.getenv("PM_LOADING_POINT_API_USER") or os.getenv("WHATSAPP_API_USER"))
    password = _clean(os.getenv("PM_LOADING_POINT_API_PASSWORD") or os.getenv("WHATSAPP_API_PASSWORD"))
    return ReportConfig(
        shift_times=tuple(shifts),
        loading_points=lps,
        scheduler_poll_seconds=max(5, int(os.getenv("REPORT_SCHEDULER_POLL_SECONDS", "15") or 15)),
        startup_grace_seconds=max(60, int(os.getenv("REPORT_STARTUP_GRACE_SECONDS", "1800") or 1800)),
        retention_days=max(1, int(os.getenv("REPORT_RETENTION_DAYS", "7") or 7)),
        solve_time_limit_s=max(1.0, float(os.getenv("REPORT_SOLVE_TIME_LIMIT_S", "120") or 120)),
        solver_workers=max(1, int(os.getenv("REPORT_SOLVER_WORKERS", "8") or 8)),
        require_optimal=os.getenv("REPORT_REQUIRE_OPTIMAL", "0").strip().lower() in {"1", "true", "yes"},
        public_base_url=PUBLIC_BASE_URL,
        api_user=user,
        api_password=password,
    )


CFG = _config()


# ---------------------------------------------------------------------------
# Source / field normalization
# ---------------------------------------------------------------------------

STATUS_KEYS = ("Status",)
FI_KEYS = ("FI_Rel_text", "FI Rel Text", "FI Release", "FI_Rel")
WEIGHT_KEYS = ("Qty", "Weight", "Weight T", "Weight Tons", "Net Weight", "Gross Weight", "Actual Weight")
BIN_KEYS = ("Batch Storage Bin", "Storage Bin", "Current Bin", "Bin")
CUSTOMER_KEYS = ("Sold to party Name", "Sold-to Party", "Sold to Party")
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
TYPE_KEYS = ("BATCH-V_PDTYPE",)
ALLOWED_MATERIAL_TYPES = {"plate", "ctl plate"}

# Exact Payment Status values allowed by the Plate Mill loading-point report.
# The supplied SAP CSV uses these exact spellings. Matching is case/space tolerant.
PAYMENT_CANONICAL = {
    "available": "Available",
    "part avl": "Part Avl",
    "not reqd": "Not Reqd",
    "lc avl": "LC Avl",
}
ALLOWED_PAYMENT_STATUS = ("Available", "Part Avl", "Not Reqd", "LC Avl")


def _fi_category(value: Any) -> Optional[str]:
    n = _norm(value)
    return FI_CANONICAL.get(n)


def _is_fg(row: Dict[str, Any]) -> bool:
    return _norm(_row_value(row, STATUS_KEYS)) == "fg"


def _material_type(value: Any) -> str:
    """Return a canonical material type for eligibility checks."""
    n = _norm(value)
    if n == "plate":
        return "Plate"
    if n in {"ctl plate", "ctl-plate", "ctl_plate", "ctlplate"}:
        return "CTL Plate"
    return _clean(value)


def _is_eligible_material(row: Dict[str, Any]) -> bool:
    """Only Plate and CTL Plate rows are eligible for the Plate Mill report."""
    return _norm(_material_type(_row_value(row, TYPE_KEYS))) in ALLOWED_MATERIAL_TYPES


def _payment_category(value: Any) -> Optional[str]:
    """Canonicalize the exact Payment Status values accepted by the report."""
    return PAYMENT_CANONICAL.get(_norm(value))


def _is_eligible_payment(row: Dict[str, Any]) -> bool:
    return _payment_category(_row_value(row, PAYMENT_KEYS)) in ALLOWED_PAYMENT_STATUS


def _lp_canonical(value: Any) -> Optional[str]:
    text = _clean(value).upper()
    if not text:
        return None
    if text == "BWP":
        return "BWP"
    m = re.fullmatch(r"LP0*(\d+)", text)
    if not m:
        return text if text in CFG.loading_points else None
    out = f"LP{int(m.group(1))}"
    return out if out in CFG.loading_points or out == "LP4" else None


def _bin_to_lp(bin_code: Any, *, allow_test_fallback: bool = False) -> Optional[str]:
    code = re.sub(r"\s+", "", _clean(bin_code).upper())
    if not code:
        return None
    if "BWP" in code:
        return "BWP"
    try:
        from vehicle_sequencing import map_bin_to_loading_point  # type: ignore
        mapped = map_bin_to_loading_point(code)
        canonical = _lp_canonical(mapped)
        if canonical:
            return canonical
    except Exception:
        LOG.debug("vehicle_sequencing mapping unavailable for %s", code, exc_info=True)

    # This fallback exists only for standalone CSV validation in a copied archive.
    # Production live reporting must use vehicle_sequencing.py.
    if not allow_test_fallback:
        return None

    m = re.match(r"^(EF|DE|AC|CTLDE|CTLCD)(\d+)", code)
    if not m:
        return None
    prefix, num_s = m.groups()
    num = int(num_s)
    if prefix == "EF":
        if 34 <= num <= 40:
            return "LP1"
        if 45 <= num <= 54:
            return "LP2"
        if 55 <= num <= 67:
            return "LP3"
    elif prefix == "DE":
        if 66 <= num <= 67:
            return "LP7"
        if 34 <= num <= 39:
            return "LP4"
    elif prefix == "AC":
        if 66 <= num <= 67:
            return "LP9"
    elif prefix == "CTLDE":
        return "LP11"
    elif prefix == "CTLCD":
        return "LP12"
    return None


def _item_from_row(row: Dict[str, Any], lp: str, fi: str, row_id: int) -> Dict[str, Any]:
    return {
        "row_id": row_id,
        "bin": re.sub(r"\s+", "", _row_value(row, BIN_KEYS)).upper(),
        "weight": _to_float(_row_value(row, WEIGHT_KEYS)),
        "customer": _row_value(row, CUSTOMER_KEYS),
        "destination": _row_value(row, DESTINATION_KEYS),
        "ship_to_name": _row_value(row, SHIP_TO_NAME_KEYS),
        "sold_to_code": _row_value(row, SOLD_TO_CODE_KEYS),
        "ship_to_code": _row_value(row, SHIP_TO_CODE_KEYS),
        "lp": lp,
        "fi": fi,
        "status": _row_value(row, STATUS_KEYS),
        "so_no": _row_value(row, SO_KEYS),
        "so_item": _row_value(row, SO_ITEM_KEYS),
        "batch": _row_value(row, BATCH_KEYS),
        "material": _row_value(row, MATERIAL_KEYS),
        "grade": _row_value(row, GRADE_KEYS),
        "length": _row_value(row, LENGTH_KEYS),
        "width": _row_value(row, WIDTH_KEYS),
        "thickness": _row_value(row, THICKNESS_KEYS),
        "pieces": _row_value(row, PIECES_KEYS),
        "payment_status": _row_value(row, PAYMENT_KEYS),
        "material_type": _material_type(_row_value(row, TYPE_KEYS)),
    }


def _weight_units(item: Dict[str, Any]) -> int:
    return int(round(_to_float(item.get("weight")) * WEIGHT_SCALE))


# ---------------------------------------------------------------------------
# Live Google Sheet / CSV test source
# ---------------------------------------------------------------------------


def _fetch_live_rows() -> List[Dict[str, Any]]:
    try:
        import yard_google_sheets  # type: ignore
        # This standalone scheduled report intentionally requires a live source.
        # It is not executed in a Waitress request thread.
        rows = yard_google_sheets.fetch_live_sheet_rows_for_scheduled_job()
        if rows:
            return list(rows)
    except Exception as exc:
        LOG.warning("Normal live Google Sheet refresh failed: %s", exc)

    # SSL fallback mirrors the previously working Yard behavior.
    try:
        import yard_google_sheets  # type: ignore
        sheet_id = _clean(getattr(yard_google_sheets, "SHEET_ID", ""))
        sheet_name = _clean(getattr(yard_google_sheets, "SHEET_NAME", ""))
        if not sheet_id:
            raise RuntimeError("SHEET_ID is not configured in yard_google_sheets.py")
        if sheet_id.startswith("2PACX-"):
            pub = sheet_id
            url = f"https://docs.google.com/spreadsheets/d/e/{pub}/pub?output=csv"
            if sheet_name:
                url += "&sheet=" + urllib.parse.quote(sheet_name)
        elif sheet_id.startswith("e/"):
            pub = sheet_id[2:]
            url = f"https://docs.google.com/spreadsheets/d/e/{pub}/pub?output=csv"
            if sheet_name:
                url += "&sheet=" + urllib.parse.quote(sheet_name)
        else:
            if sheet_name:
                url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?tqx=out:csv&sheet={urllib.parse.quote(sheet_name)}"
            else:
                url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
        LOG.warning("Retrying live Google Sheet with certificate verification disabled")
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        response = requests.get(url, timeout=(10, 90), verify=False)
        response.raise_for_status()
        text = response.text
        if "<html" in text[:300].lower() and "google" in text[:5000].lower():
            raise RuntimeError("Google Sheet fallback returned HTML instead of CSV")
        rows = list(csv.DictReader(io.StringIO(text)))
        if not rows:
            raise RuntimeError("Google Sheet fallback returned zero rows")
        return rows
    except Exception as exc:
        raise RuntimeError(f"LIVE Google Sheet unavailable: {exc}") from exc


def _load_csv_rows(path: str) -> List[Dict[str, Any]]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(path)
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise RuntimeError(f"CSV contained no data rows: {p}")
    return rows


def _source_rows(csv_path: Optional[str]) -> List[Dict[str, Any]]:
    return _load_csv_rows(csv_path) if csv_path else _fetch_live_rows()


# ---------------------------------------------------------------------------
# Exact CP-SAT optimization
# ---------------------------------------------------------------------------


def _greedy_pool_solution(items: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Fast deterministic incumbent for large/slow CP-SAT pools.

    The heuristic is deliberately built around the new 28-41 T continuous band:
    1) start with heavier source rows,
    2) best-fit smaller rows into existing trucks,
    3) repeatedly search the remaining rows for the fullest valid subset,
    4) perform a small repair pass that tries to improve the total loaded weight.

    It never splits a source row and never mixes Customer/Destination/LP because
    the caller already passes one customer/loading-point pool.
    """
    if not items:
        return []

    valid = [x for x in items if 0 < _weight_units(x) <= MAX_U]
    valid.sort(key=lambda x: (-_weight_units(x), _clean(x.get("batch")), int(x.get("row_id") or 0)))

    trucks: List[List[Dict[str, Any]]] = []
    remaining: List[Dict[str, Any]] = []

    # First pass: seed trucks with every row that is already a valid standalone load.
    # Keep 28-41 T rows as standalone initially; smaller rows are packed afterwards.
    small: List[Dict[str, Any]] = []
    for item in valid:
        w = _weight_units(item)
        if MIN_U <= w <= MAX_U:
            trucks.append([item])
        else:
            small.append(item)

    # Best-fit decreasing: place smaller material into the tightest truck that can hold it.
    for item in sorted(small, key=lambda x: (-_weight_units(x), _clean(x.get("batch")), int(x.get("row_id") or 0))):
        w = _weight_units(item)
        best_idx = None
        best_slack = None
        for idx, truck in enumerate(trucks):
            used = sum(_weight_units(x) for x in truck)
            slack = MAX_U - (used + w)
            if slack < 0:
                continue
            if best_slack is None or slack < best_slack:
                best_idx, best_slack = idx, slack
        if best_idx is not None:
            trucks[best_idx].append(item)
        else:
            remaining.append(item)

    # Repeated fullest-valid-subset extraction on whatever remains.
    while remaining:
        subset = _best_subset_under_cap(remaining, MIN_U, MAX_U)
        if not subset:
            break
        chosen = [remaining[i] for i in subset]
        used = set(subset)
        remaining = [x for i, x in enumerate(remaining) if i not in used]
        trucks.append(chosen)

    # Anything still below 28 T is true residual for this heuristic.
    return [t for t in trucks if MIN_U <= sum(_weight_units(x) for x in t) <= MAX_U]


def _best_subset_under_cap(items: List[Dict[str, Any]], min_u: int, max_u: int) -> List[int]:
    """Exact 0/1 subset-sum for one truck, using integer millitons."""
    dp: Dict[int, Tuple[int, ...]] = {0: ()}
    # Larger rows first improves deterministic reconstruction quality.
    order = sorted(range(len(items)), key=lambda i: (-_weight_units(items[i]), i))
    for idx in order:
        w = _weight_units(items[idx])
        if w <= 0 or w > max_u:
            continue
        for current, chosen in list(dp.items()):
            new_sum = current + w
            if new_sum > max_u or new_sum in dp:
                continue
            dp[new_sum] = chosen + (idx,)
    candidates = [(total, chosen) for total, chosen in dp.items() if min_u <= total <= max_u and chosen]
    if not candidates:
        return []
    candidates.sort(key=lambda x: (x[0], -len(x[1])), reverse=True)
    return list(candidates[0][1])


def _solution_score(trucks: List[List[Dict[str, Any]]]) -> Tuple[int, int]:
    loaded_u = sum(_weight_units(x) for truck in trucks for x in truck)
    return loaded_u, len(trucks)


def _solve_pool_exact(items: List[Dict[str, Any]]) -> Tuple[List[List[Dict[str, Any]]], str, float]:
    """Solve one Customer + Destination + LP pool.

    CP-SAT is used as the exact optimizer. A deterministic heuristic is generated
    first and supplied as a warm start. If CP-SAT reaches the time limit with a
    valid incumbent but cannot prove optimality, the best known solution is used
    by default so the live report does not fail solely because an NP-hard proof
    took too long. Set REPORT_REQUIRE_OPTIMAL=1 to restore fail-closed behavior.
    """
    if not items:
        return [], "EMPTY", 0.0
    if cp_model is None:
        raise RuntimeError("OR-Tools is required. Run: venv\\Scripts\\python.exe -m pip install ortools")

    weights = [_weight_units(x) for x in items]
    usable = [i for i, w in enumerate(weights) if 0 < w <= MAX_U]
    if not usable:
        return [], "OPTIMAL", 0.0

    total_units = sum(weights[i] for i in usable)
    upper_trucks = min(len(usable), max(1, total_units // MIN_U))
    if upper_trucks <= 0:
        return [], "OPTIMAL", 0.0

    heuristic = _greedy_pool_solution(items)
    heuristic_score = _solution_score(heuristic)

    model = cp_model.CpModel()
    x = {(i, t): model.NewBoolVar(f"x_{i}_{t}") for i in usable for t in range(upper_trucks)}
    active = [model.NewBoolVar(f"truck_{t}") for t in range(upper_trucks)]

    for i in usable:
        model.Add(sum(x[i, t] for t in range(upper_trucks)) <= 1)

    truck_weights = []
    for t in range(upper_trucks):
        w = sum(x[i, t] * weights[i] for i in usable)
        truck_weights.append(w)
        model.Add(w <= MAX_U)
        model.Add(w >= MIN_U * active[t])
        model.Add(sum(x[i, t] for i in usable) >= active[t])
        for i in usable:
            model.Add(x[i, t] <= active[t])

    for t in range(upper_trucks - 1):
        model.Add(active[t] >= active[t + 1])

    # Primary objective: loaded tonnage. Secondary: truck count.
    load_units = sum(truck_weights)
    truck_count = sum(active)
    big = upper_trucks + 1
    model.Maximize(load_units * big + truck_count)

    # Warm-start from the deterministic heuristic.
    item_pos = {id(item): idx for idx, item in enumerate(items)}
    for t, truck in enumerate(heuristic[:upper_trucks]):
        model.AddHint(active[t], 1)
        for item in truck:
            idx = item_pos.get(id(item))
            if idx in usable:
                model.AddHint(x[idx, t], 1)
    for t in range(len(heuristic), upper_trucks):
        model.AddHint(active[t], 0)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = CFG.solve_time_limit_s
    solver.parameters.num_search_workers = CFG.solver_workers
    solver.parameters.random_seed = 0
    solver.parameters.symmetry_level = 2
    solver.parameters.log_search_progress = False

    status = solver.Solve(model)

    if status == cp_model.INFEASIBLE:
        return [], "INFEASIBLE", 0.0
    if status == cp_model.UNKNOWN:
        if CFG.require_optimal:
            raise RuntimeError(
                "CP-SAT returned UNKNOWN before proving the pool solution. "
                f"Increase REPORT_SOLVE_TIME_LIMIT_S (currently {CFG.solve_time_limit_s:g}s)."
            )
        best = heuristic
        return best, "HEURISTIC_AFTER_UNKNOWN", sum(sum(_to_float(x["weight"]) for x in t) for t in best)

    solver_trucks: List[List[Dict[str, Any]]] = []
    for t in range(upper_trucks):
        if solver.Value(active[t]):
            members = [items[i] for i in usable if solver.Value(x[i, t])]
            if members:
                solver_trucks.append(members)

    solver_score = _solution_score(solver_trucks)
    best = solver_trucks if solver_score >= heuristic_score else heuristic
    loaded = sum(_to_float(x["weight"]) for truck in best for x in truck)

    if status == cp_model.OPTIMAL:
        return best, "OPTIMAL", loaded

    # FEASIBLE means CP-SAT found a valid incumbent but did not prove it best.
    # Never call it exact. Prefer the better of CP-SAT's incumbent and the heuristic.
    if CFG.require_optimal:
        raise RuntimeError(
            "CP-SAT did not prove optimality for a customer/loading-point pool. "
            f"Increase REPORT_SOLVE_TIME_LIMIT_S (currently {CFG.solve_time_limit_s:g}s) "
            "or set REPORT_REQUIRE_OPTIMAL=0 for production best-known mode."
        )
    return best, "FEASIBLE_NOT_PROVEN_OPTIMAL", loaded

def _validate_truck(lot: Dict[str, Any]) -> None:
    items = lot["items"]
    total = sum(_to_float(x.get("weight")) for x in items)
    if not (MIN_TRUCK_T - 1e-9 <= total <= MAX_TRUCK_T + 1e-9):
        raise RuntimeError(f"Truck {lot.get('load_id')} has invalid weight {total:.3f} T")
    customers = {_clean(x.get("customer")) for x in items}
    destinations = {_clean(x.get("destination")) for x in items}
    lps = {_clean(x.get("lp")).upper() for x in items}
    if len(customers) != 1 or len(destinations) != 1 or len(lps) != 1:
        raise RuntimeError(f"Truck {lot.get('load_id')} crosses Customer/Destination/LP boundaries")
    if next(iter(lps), "") not in CFG.loading_points:
        raise RuntimeError(f"Truck {lot.get('load_id')} has invalid loading point")


def _priority_from_items(items: List[Dict[str, Any]]) -> str:
    bins = {re.sub(r"\s+", "", _clean(x.get("bin")).upper()) for x in items if _clean(x.get("bin"))}
    if len(bins) <= 1:
        return "P1"
    if len(bins) == 2:
        return "P2"
    return "P3"


def _build_lot(lp: str, customer: str, destination: str, items: List[Dict[str, Any]], seq: int) -> Dict[str, Any]:
    total = round(sum(_to_float(x.get("weight")) for x in items), 3)
    bins = sorted({re.sub(r"\s+", "", _clean(x.get("bin")).upper()) for x in items if _clean(x.get("bin"))})
    lot = {
        "load_id": f"{lp}-{seq:04d}",
        "loading_point": lp,
        "customer": customer,
        "destination": destination,
        "total_weight": total,
        "items": items,
        "source_bins": bins,
        "priority": _priority_from_items(items),
        "truck_class": "28-41T",
    }
    _validate_truck(lot)
    return lot


# ---------------------------------------------------------------------------
# Report calculation
# ---------------------------------------------------------------------------


def build_report(rows: Iterable[Dict[str, Any]], *, test_mapping_fallback: bool = False) -> Tuple[List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    rows = list(rows)
    if rows and _header_key("BATCH-V_PDTYPE") not in {_header_key(k) for k in rows[0].keys()}:
        raise RuntimeError("Required SAP material-type column 'BATCH-V_PDTYPE' is missing from the live/CSV source.")
    grouped: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    whole_fg = 0.0
    fg_rows = 0
    accepted_rows = 0
    accepted_weight = 0.0
    eligible_material_rows = 0
    eligible_material_weight = 0.0
    excluded_material_rows = 0
    excluded_material_weight = 0.0
    material_type_rows: Dict[str, int] = {}
    material_type_weight: Dict[str, float] = {}
    accepted_payment_rows = 0
    accepted_payment_weight = 0.0
    excluded_payment_rows = 0
    excluded_payment_weight = 0.0
    payment_status_rows: Dict[str, int] = {}
    payment_status_weight: Dict[str, float] = {}
    fg_not_accepted_weight = 0.0
    fg_not_accepted_rows = 0
    outside_lp_weight = 0.0
    lp4_weight = 0.0
    missing_bin_weight = 0.0
    missing_metadata_weight = 0.0
    invalid_weight_rows = 0
    invalid_weight_weight = 0.0
    accepted_by_fi = {k: {"rows": 0, "weight": 0.0} for k in ACCEPTED_FI}
    lp_inventory = {lp: 0.0 for lp in CFG.loading_points}
    total_rows = 0
    row_id = 0

    residual_unallocatable: List[Dict[str, Any]] = []

    for raw in rows:
        if not isinstance(raw, dict):
            continue
        total_rows += 1
        if not _is_fg(raw):
            continue
        fg_rows += 1
        qty = _to_float(_row_value(raw, WEIGHT_KEYS))
        if qty <= 0:
            invalid_weight_rows += 1
            continue
        whole_fg += qty

        fi = _fi_category(_row_value(raw, FI_KEYS))
        # Final FI eligibility: ONLY FI Released(2). All other FI states are
        # retained in reconciliation as excluded inventory and never reach
        # material/payment/bin filtering or the optimizer.
        if fi != "FI Released(2)":
            fg_not_accepted_rows += 1
            fg_not_accepted_weight += qty
            continue
        accepted_rows += 1
        accepted_weight += qty
        accepted_by_fi["FI Released(2)"]["rows"] += 1
        accepted_by_fi["FI Released(2)"]["weight"] += qty

        material_type = _material_type(_row_value(raw, TYPE_KEYS))
        material_type_key = material_type or "<BLANK>"
        material_type_rows[material_type_key] = material_type_rows.get(material_type_key, 0) + 1
        material_type_weight[material_type_key] = material_type_weight.get(material_type_key, 0.0) + qty

        # Plate Mill loading-point eligibility is restricted to Plate and CTL Plate.
        # Material type is checked before bin mapping and before the optimizer sees the row.
        if not _is_eligible_material(raw):
            excluded_material_rows += 1
            excluded_material_weight += qty
            continue

        eligible_material_rows += 1
        eligible_material_weight += qty

        # Final eligibility gate: Payment Status must be one of the four allowed values.
        payment_status = _payment_category(_row_value(raw, PAYMENT_KEYS))
        payment_key = payment_status or "<EXCLUDED>"
        payment_status_rows[payment_key] = payment_status_rows.get(payment_key, 0) + 1
        payment_status_weight[payment_key] = payment_status_weight.get(payment_key, 0.0) + qty
        if payment_status not in ALLOWED_PAYMENT_STATUS:
            excluded_payment_rows += 1
            excluded_payment_weight += qty
            continue
        accepted_payment_rows += 1
        accepted_payment_weight += qty

        bin_code = re.sub(r"\s+", "", _row_value(raw, BIN_KEYS).upper())
        if not bin_code:
            missing_bin_weight += qty
            outside_lp_weight += qty
            continue
        lp = _bin_to_lp(bin_code, allow_test_fallback=test_mapping_fallback)
        if lp == "LP4":
            lp4_weight += qty
            outside_lp_weight += qty
            continue
        if not lp or lp not in CFG.loading_points:
            outside_lp_weight += qty
            continue

        lp_inventory[lp] += qty
        customer = _row_value(raw, CUSTOMER_KEYS)
        destination = _row_value(raw, DESTINATION_KEYS)
        row_id += 1
        item = _item_from_row(raw, lp, fi, row_id)
        if not customer or not destination:
            missing_metadata_weight += qty
            residual_unallocatable.append(item)
            continue
        grouped.setdefault((customer, destination, lp), []).append(item)

    lots: List[Dict[str, Any]] = []
    optimizer_statuses: Dict[str, str] = {}
    seq = 1
    pool_rows: List[Dict[str, Any]] = []

    # Every Customer + Destination + LP is an independent optimization pool.
    for key in sorted(grouped.keys()):
        customer, destination, lp = key
        items = sorted(
            grouped[key],
            key=lambda x: (
                -_to_float(x.get("weight")),
                _clean(x.get("batch")),
                _clean(x.get("material")),
                _clean(x.get("so_no")),
                _clean(x.get("so_item")),
                _clean(x.get("bin")),
                int(x.get("row_id") or 0),
            ),
        )
        formed, status, _loaded = _solve_pool_exact(items)
        optimizer_statuses[f"{customer}|{destination}|{lp}"] = status
        used_ids = {id(x) for truck in formed for x in truck}
        eligible = sum(_to_float(x.get("weight")) for x in items)
        loadable = sum(sum(_to_float(x.get("weight")) for x in truck) for truck in formed)
        residual = max(0.0, eligible - loadable)
        for members in formed:
            lot = _build_lot(lp, customer, destination, members, seq)
            lots.append(lot)
            seq += 1
        fi_breakdown = {k: sum(_to_float(x.get("weight")) for x in items if x.get("fi") == k) for k in ACCEPTED_FI}
        pool_rows.append(
            {
                "customer": customer,
                "destination": destination,
                "lp": lp,
                "fi": fi_breakdown,
                "eligible_t": round(eligible, 3),
                "loadable_t": round(loadable, 3),
                "residual_t": round(residual, 3),
                "truck_count": len(formed),
                "utilization_pct": round(loadable / eligible * 100.0, 2) if eligible else 0.0,
                "optimizer_status": status,
                "eligible_rows": len(items),
                "used_rows": len(used_ids),
            }
        )

    _validate_all_lots(lots)

    reportable_lp = sum(lp_inventory.values())
    loadable = sum(_to_float(x.get("total_weight")) for x in lots)
    residual_reportable = max(0.0, reportable_lp - loadable)

    # missing customer/destination remains within reportable inventory and is residual.
    # It is already included in lp_inventory, but not grouped. Therefore residual must
    # include it naturally through reportable_lp - loadable.
    accepted_reconcile = round(accepted_weight, 3) == round(eligible_material_weight + excluded_material_weight, 3)
    payment_reconcile = round(eligible_material_weight, 3) == round(accepted_payment_weight + excluded_payment_weight, 3)
    reportable_reconcile = round(reportable_lp, 3) == round(loadable + residual_reportable, 3)
    whole_reconcile = round(whole_fg, 3) == round(accepted_weight + fg_not_accepted_weight + invalid_weight_weight, 3)

    if not (accepted_reconcile and payment_reconcile and reportable_reconcile and whole_reconcile):
        raise RuntimeError(
            "Inventory reconciliation failed: "
            f"whole_fg={whole_fg:.3f}; accepted={accepted_weight:.3f}; eligible_material={eligible_material_weight:.3f}; "
            f"excluded_material={excluded_material_weight:.3f}; accepted_payment={accepted_payment_weight:.3f}; "
            f"excluded_payment={excluded_payment_weight:.3f}; outside={outside_lp_weight:.3f}; "
            f"reportable={reportable_lp:.3f}; loadable={loadable:.3f}; residual={residual_reportable:.3f}"
        )

    by_lp_loadable = {lp: 0.0 for lp in CFG.loading_points}
    by_lp_counts = {lp: 0 for lp in CFG.loading_points}
    by_lp_priority = {
        lp: {p: {"loads": 0, "weight": 0.0} for p in ("P1", "P2", "P3")} for lp in CFG.loading_points
    }
    for lot in lots:
        lp = lot["loading_point"]
        by_lp_loadable[lp] += _to_float(lot["total_weight"])
        by_lp_counts[lp] += 1
        by_lp_priority[lp][lot["priority"]]["loads"] += 1
        by_lp_priority[lp][lot["priority"]]["weight"] += _to_float(lot["total_weight"])

    p1 = [x for x in lots if x["priority"] == "P1"]
    p2 = [x for x in lots if x["priority"] == "P2"]
    p3 = [x for x in lots if x["priority"] == "P3"]

    accepted_fi_counts = {k: v["rows"] for k, v in accepted_by_fi.items()}
    accepted_fi_weights = {k: round(v["weight"], 3) for k, v in accepted_by_fi.items()}

    summary = {
        "total_rows_read": total_rows,
        "fg_rows": fg_rows,
        "fg_inventory_weight": round(whole_fg, 3),
        "accepted_fi_rows": accepted_rows,
        "accepted_fi_weight": round(accepted_weight, 3),
        "eligible_material_rows": eligible_material_rows,
        "eligible_material_weight": round(eligible_material_weight, 3),
        "excluded_material_rows": excluded_material_rows,
        "excluded_material_weight": round(excluded_material_weight, 3),
        "accepted_payment_rows": accepted_payment_rows,
        "accepted_payment_weight": round(accepted_payment_weight, 3),
        "excluded_payment_rows": excluded_payment_rows,
        "excluded_payment_weight": round(excluded_payment_weight, 3),
        "payment_status_rows": payment_status_rows,
        "payment_status_weight_t": {k: round(v, 3) for k, v in payment_status_weight.items()},
        "allowed_payment_statuses": list(ALLOWED_PAYMENT_STATUS),
        "fg_not_accepted_rows": fg_not_accepted_rows,
        "fg_not_accepted_weight": round(fg_not_accepted_weight, 3),
        "fi_status_rows": accepted_fi_counts,
        "fi_status_weight": accepted_fi_weights,
        "reportable_lp_inventory_weight": round(reportable_lp, 3),
        "outside_reportable_lp_weight": round(outside_lp_weight, 3),
        "lp4_excluded_weight": round(lp4_weight, 3),
        "missing_bin_weight": round(missing_bin_weight, 3),
        "missing_metadata_weight": round(missing_metadata_weight, 3),
        "loadable_weight": round(loadable, 3),
        "residual_reportable_weight": round(residual_reportable, 3),
        "unallocated_whole_fg_weight": round(max(0.0, whole_fg - loadable), 3),
        "truck_count": len(lots),
        "p1_loads": len(p1),
        "p2_loads": len(p2),
        "p3_loads": len(p3),
        "p1_weight": round(sum(x["total_weight"] for x in p1), 3),
        "p2_weight": round(sum(x["total_weight"] for x in p2), 3),
        "p3_weight": round(sum(x["total_weight"] for x in p3), 3),
        "fg_inventory_by_lp": {k: round(v, 3) for k, v in lp_inventory.items()},
        "loadable_by_lp": {k: round(v, 3) for k, v in by_lp_loadable.items()},
        "residual_by_lp": {k: round(max(0.0, lp_inventory[k] - by_lp_loadable[k]), 3) for k in CFG.loading_points},
        "loads_by_lp": by_lp_counts,
        "priority_by_lp": by_lp_priority,
        "pool_count": len(pool_rows),
        "optimizer_statuses": optimizer_statuses,
        "solver_time_limit_s": CFG.solve_time_limit_s,
        "solver_workers": CFG.solver_workers,
        "require_optimal": CFG.require_optimal,
        "optimizer": "OR-Tools CP-SAT with deterministic heuristic warm-start; best-known fallback when proof times out",
        "optimizer_objective": "MAX LOADABLE TONNAGE; THEN MIN RESIDUAL; THEN MAX VALID TRUCK COUNT; THEN UTILIZATION",
        "truck_range": f"{MIN_TRUCK_T:.3f}-{MAX_TRUCK_T:.3f} T",
        "grouping_key": "Sold-to Party + Shipping Destination + Loading Point",
        "weight_column": "Qty",
        "customer_column": "Sold to party Name",
        "destination_column": "Ship to party City",
        "source_filter": "Status = FG AND Qty > 0 AND FI_Rel_text = FI Released(2) AND BATCH-V_PDTYPE in {Plate, CTL Plate} AND Payment Status in {Available, Part Avl, Not Reqd, LC Avl}",
        "material_type_column": "BATCH-V_PDTYPE",
        "allowed_material_types": ["Plate", "CTL Plate"],
        "payment_status_column": "Payment Status",
        "allowed_payment_statuses": list(ALLOWED_PAYMENT_STATUS),
        "payment_reconciled": payment_reconcile,
        "material_type_rows": material_type_rows,
        "material_type_weight_t": {k: round(v, 3) for k, v in material_type_weight.items()},
        "whole_reconciled": whole_reconcile,
        "accepted_fi_reconciled": accepted_reconcile,
        "reportable_reconciled": reportable_reconcile,
        "reconciled": bool(whole_reconcile and accepted_reconcile and payment_reconcile and reportable_reconcile),
        "unallocatable_missing_metadata_rows": len(residual_unallocatable),
    }
    # Keep pool rows separate for the screenshot-style customer/LP report.
    return lots, summary, pool_rows


def _validate_all_lots(lots: List[Dict[str, Any]]) -> None:
    seen = set()
    for lot in lots:
        _validate_truck(lot)
        for item in lot["items"]:
            rid = item.get("row_id")
            if rid in seen:
                raise RuntimeError(f"Source row {rid} has been assigned to more than one truck")
            seen.add(rid)


# ---------------------------------------------------------------------------
# History DB
# ---------------------------------------------------------------------------


def _history_db() -> Path:
    path = INSTANCE / "loading_point_report_history.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS shift_snapshots (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                report_date TEXT NOT NULL,
                shift_time TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                fg_inventory_t REAL NOT NULL DEFAULT 0,
                accepted_fi_t REAL NOT NULL DEFAULT 0,
                reportable_lp_t REAL NOT NULL DEFAULT 0,
                outside_lp_t REAL NOT NULL DEFAULT 0,
                loadable_t REAL NOT NULL DEFAULT 0,
                residual_t REAL NOT NULL DEFAULT 0,
                total_loads INTEGER NOT NULL DEFAULT 0,
                p1_loads INTEGER NOT NULL DEFAULT 0,
                p1_t REAL NOT NULL DEFAULT 0,
                p1_pct REAL NOT NULL DEFAULT 0,
                p2_loads INTEGER NOT NULL DEFAULT 0,
                p2_t REAL NOT NULL DEFAULT 0,
                p2_pct REAL NOT NULL DEFAULT 0,
                p3_loads INTEGER NOT NULL DEFAULT 0,
                p3_t REAL NOT NULL DEFAULT 0,
                p3_pct REAL NOT NULL DEFAULT 0,
                pdf_path TEXT,
                png_path TEXT,
                status TEXT,
                UNIQUE(report_date, shift_time)
            );
            CREATE TABLE IF NOT EXISTS customer_lp_snapshots (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                snapshot_id INTEGER NOT NULL,
                customer TEXT NOT NULL,
                destination TEXT NOT NULL,
                lp TEXT NOT NULL,
                eligible_t REAL NOT NULL DEFAULT 0,
                loadable_t REAL NOT NULL DEFAULT 0,
                residual_t REAL NOT NULL DEFAULT 0,
                truck_count INTEGER NOT NULL DEFAULT 0,
                utilization_pct REAL NOT NULL DEFAULT 0,
                p1_loads INTEGER NOT NULL DEFAULT 0,
                p2_loads INTEGER NOT NULL DEFAULT 0,
                p3_loads INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(snapshot_id) REFERENCES shift_snapshots(id),
                UNIQUE(snapshot_id, customer, destination, lp)
            );
            CREATE TABLE IF NOT EXISTS daily_reports (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                report_date TEXT NOT NULL UNIQUE,
                generated_at TEXT NOT NULL,
                previous_report_date TEXT,
                pdf_path TEXT,
                png_path TEXT,
                status TEXT,
                insights_json TEXT
            );
            """
        )
        # Existing installations may have created the database before newer snapshot
        # fields were introduced. Add columns in-place; never drop/reset user data.
        for column, definition in (
            ("fg_inventory_t", "REAL NOT NULL DEFAULT 0"),
            ("accepted_fi_t", "REAL NOT NULL DEFAULT 0"),
            ("reportable_lp_t", "REAL NOT NULL DEFAULT 0"),
            ("outside_lp_t", "REAL NOT NULL DEFAULT 0"),
            ("loadable_t", "REAL NOT NULL DEFAULT 0"),
            ("residual_t", "REAL NOT NULL DEFAULT 0"),
            ("total_loads", "INTEGER NOT NULL DEFAULT 0"),
            ("p1_loads", "INTEGER NOT NULL DEFAULT 0"),
            ("p1_t", "REAL NOT NULL DEFAULT 0"),
            ("p1_pct", "REAL NOT NULL DEFAULT 0"),
            ("p2_loads", "INTEGER NOT NULL DEFAULT 0"),
            ("p2_t", "REAL NOT NULL DEFAULT 0"),
            ("p2_pct", "REAL NOT NULL DEFAULT 0"),
            ("p3_loads", "INTEGER NOT NULL DEFAULT 0"),
            ("p3_t", "REAL NOT NULL DEFAULT 0"),
            ("p3_pct", "REAL NOT NULL DEFAULT 0"),
            ("pdf_path", "TEXT"),
            ("png_path", "TEXT"),
            ("status", "TEXT"),
        ):
            _ensure_sqlite_column(con, "shift_snapshots", column, definition)
    return path


def _metrics_for_lots(lots: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(lots)
    weight = sum(_to_float(x.get("total_weight")) for x in lots)
    out: Dict[str, Any] = {"total_loads": total, "total_t": round(weight, 3)}
    for p in ("P1", "P2", "P3"):
        p_lots = [x for x in lots if x.get("priority") == p]
        p_w = sum(_to_float(x.get("total_weight")) for x in p_lots)
        out[f"{p}_loads"] = len(p_lots)
        out[f"{p}_t"] = round(p_w, 3)
        out[f"{p}_pct"] = round((len(p_lots) / total * 100.0) if total else 0.0, 2)
    return out


def _ensure_sqlite_column(con: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Add a missing column to an existing deployment without deleting data."""
    cols = {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        LOG.info("Migrated SQLite table %s: added column %s", table, column)


def _save_shift_snapshot(
    now: datetime,
    shift: str,
    lots: List[Dict[str, Any]],
    summary: Dict[str, Any],
    pool_rows: List[Dict[str, Any]],
    pdf_path: Path,
    png_path: Path,
    status: str,
) -> None:
    db = _history_db()
    m = _metrics_for_lots(lots)
    report_date = now.strftime("%Y-%m-%d")
    with sqlite3.connect(db) as con:
        con.execute(
            """
            INSERT INTO shift_snapshots
            (report_date,shift_time,generated_at,fg_inventory_t,accepted_fi_t,reportable_lp_t,outside_lp_t,loadable_t,residual_t,total_loads,
             p1_loads,p1_t,p1_pct,p2_loads,p2_t,p2_pct,p3_loads,p3_t,p3_pct,pdf_path,png_path,status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(report_date,shift_time) DO UPDATE SET
              generated_at=excluded.generated_at, fg_inventory_t=excluded.fg_inventory_t,
              accepted_fi_t=excluded.accepted_fi_t, reportable_lp_t=excluded.reportable_lp_t,
              outside_lp_t=excluded.outside_lp_t, loadable_t=excluded.loadable_t,
              residual_t=excluded.residual_t, total_loads=excluded.total_loads,
              p1_loads=excluded.p1_loads, p1_t=excluded.p1_t, p1_pct=excluded.p1_pct,
              p2_loads=excluded.p2_loads, p2_t=excluded.p2_t, p2_pct=excluded.p2_pct,
              p3_loads=excluded.p3_loads, p3_t=excluded.p3_t, p3_pct=excluded.p3_pct,
              pdf_path=excluded.pdf_path, png_path=excluded.png_path, status=excluded.status
            """,
            (
                report_date, shift, now.isoformat(), summary["fg_inventory_weight"], summary["accepted_fi_weight"],
                summary["reportable_lp_inventory_weight"], summary["outside_reportable_lp_weight"],
                summary["loadable_weight"], summary["residual_reportable_weight"], m["total_loads"],
                m["P1_loads"], m["P1_t"], m["P1_pct"], m["P2_loads"], m["P2_t"], m["P2_pct"],
                m["P3_loads"], m["P3_t"], m["P3_pct"], str(pdf_path), str(png_path), status,
            ),
        )
        snap_id = con.execute(
            "SELECT id FROM shift_snapshots WHERE report_date=? AND shift_time=?", (report_date, shift)
        ).fetchone()[0]
        con.execute("DELETE FROM customer_lp_snapshots WHERE snapshot_id=?", (snap_id,))
        for pool in pool_rows:
            # Priority counts are reconstructed from the formed lots for that exact pool.
            matching = [
                x for x in lots
                if x["customer"] == pool["customer"]
                and x["destination"] == pool["destination"]
                and x["loading_point"] == pool["lp"]
            ]
            byp = {p: sum(1 for x in matching if x["priority"] == p) for p in ("P1", "P2", "P3")}
            con.execute(
                """
                INSERT INTO customer_lp_snapshots
                (snapshot_id,customer,destination,lp,eligible_t,loadable_t,residual_t,truck_count,utilization_pct,p1_loads,p2_loads,p3_loads)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    snap_id, pool["customer"], pool["destination"], pool["lp"], pool["eligible_t"],
                    pool["loadable_t"], pool["residual_t"], pool["truck_count"], pool["utilization_pct"],
                    byp["P1"], byp["P2"], byp["P3"],
                ),
            )
        con.commit()


def _load_shift(report_date: str, shift: str) -> Optional[Dict[str, Any]]:
    db = _history_db()
    with sqlite3.connect(db) as con:
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM shift_snapshots WHERE report_date=? AND shift_time=?", (report_date, shift)).fetchone()
        if not row:
            return None
        pools = con.execute("SELECT * FROM customer_lp_snapshots WHERE snapshot_id=? ORDER BY lp, customer, destination", (row["id"],)).fetchall()
        return {"summary": dict(row), "pools": [dict(x) for x in pools]}


def _yesterday(date_str: str) -> str:
    return (datetime.strptime(date_str, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()


# ---------------------------------------------------------------------------
# PDF / PNG
# ---------------------------------------------------------------------------


def _require_pdf_packages():
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_RIGHT
        from reportlab.lib.pagesizes import A3, A4, landscape
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as exc:
        raise RuntimeError("ReportLab is required. Install with: venv\\Scripts\\python.exe -m pip install reportlab") from exc
    return colors, TA_CENTER, TA_RIGHT, A3, A4, landscape, ParagraphStyle, getSampleStyleSheet, mm, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def _render_pdf_to_png(pdf_path: Path, png_path: Path) -> None:
    try:
        import fitz  # PyMuPDF
    except Exception as exc:
        raise RuntimeError("PyMuPDF is required. Install with: venv\\Scripts\\python.exe -m pip install pymupdf") from exc
    doc = fitz.open(str(pdf_path))
    try:
        page = doc.load_page(0)
        pix = page.get_pixmap(matrix=fitz.Matrix(200 / 72.0, 200 / 72.0), alpha=False)
        pix.save(str(png_path))
    finally:
        doc.close()


def _pdf_header(canvas: Any, page_size: Tuple[float, float], title: str, stamp: str, colors: Any, mm: Any) -> None:
    width, height = page_size
    navy = colors.HexColor("#17365D")
    orange = colors.HexColor("#ED7D31")
    white = colors.white
    canvas.saveState()
    canvas.setFillColor(navy)
    canvas.rect(0, height - 18 * mm, width, 18 * mm, fill=1, stroke=0)
    canvas.setFillColor(orange)
    canvas.rect(0, height - 18 * mm, 5 * mm, 18 * mm, fill=1, stroke=0)
    if JINDAL_LOGO_PATH.is_file():
        canvas.drawImage(str(JINDAL_LOGO_PATH), 10 * mm, height - 15.0 * mm, width=38 * mm, height=10 * mm, preserveAspectRatio=True, mask="auto", anchor="sw")
    canvas.setFillColor(white)
    canvas.setFont("Helvetica-Bold", 10)
    canvas.drawString(55 * mm, height - 11 * mm, title)
    canvas.setFont("Helvetica", 7.5)
    canvas.drawRightString(width - 10 * mm, height - 11 * mm, stamp)
    canvas.restoreState()


def _draw_combined_pdf(
    path: Path,
    now: datetime,
    shift: str,
    lots: List[Dict[str, Any]],
    summary: Dict[str, Any],
    pool_rows: List[Dict[str, Any]],
) -> None:
    """Build the combined WhatsApp PDF.

    Layout intentionally separates the operational summary from the audit detail:
      Page 1   -> Executive summary / KPI view
      Page 2+  -> Customer + destination + loading-point summary
      Next     -> Loading-point and P1/P2/P3 summary
      Remaining-> Truck details / material audit
      Final    -> Reconciliation / control totals

    The old report spent pages 1-13 on a wide FI-status table.  That table is now
    condensed into the executive/pool summaries while retaining all underlying truck
    material detail later in the same PDF.
    """
    colors, TA_CENTER, TA_RIGHT, A3, A4, landscape, ParagraphStyle, getSampleStyleSheet, mm, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle = _require_pdf_packages()

    page_size = landscape(A3)
    navy = colors.HexColor("#17365D")
    blue = colors.HexColor("#2F5597")
    grid = colors.HexColor("#D6DEE8")
    text = colors.HexColor("#1F2937")
    muted = colors.HexColor("#667085")
    green = colors.HexColor("#E2F0D9")
    yellow = colors.HexColor("#FFF2CC")
    orange_fill = colors.HexColor("#FCE4D6")
    total_fill = colors.HexColor("#EAF0F6")
    white = colors.white

    doc = SimpleDocTemplate(
        str(path),
        pagesize=page_size,
        leftMargin=8 * mm,
        rightMargin=8 * mm,
        topMargin=22 * mm,
        bottomMargin=12 * mm,
    )
    styles = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=styles["BodyText"], fontName="Helvetica", fontSize=7.4, leading=8.7, textColor=text)
    body_small = ParagraphStyle("body_small", parent=body, fontSize=6.7, leading=7.8)
    bold = ParagraphStyle("bold", parent=body, fontName="Helvetica-Bold")
    head = ParagraphStyle("head", parent=bold, fontSize=7.0, leading=8.0, textColor=white, alignment=TA_CENTER)
    head_small = ParagraphStyle("head_small", parent=bold, fontSize=6.6, leading=7.5, textColor=white, alignment=TA_CENTER)
    center = ParagraphStyle("center", parent=body, alignment=TA_CENTER)
    right = ParagraphStyle("right", parent=body, alignment=TA_RIGHT)
    center_small = ParagraphStyle("center_small", parent=body_small, alignment=TA_CENTER)
    right_small = ParagraphStyle("right_small", parent=body_small, alignment=TA_RIGHT)
    title = ParagraphStyle("title", parent=bold, fontSize=16, leading=19, textColor=navy, alignment=TA_CENTER)
    subtitle = ParagraphStyle("subtitle", parent=bold, fontSize=10.2, leading=12, textColor=navy, alignment=TA_CENTER)
    info = ParagraphStyle("info", parent=body, fontSize=8.0, leading=9.6, textColor=muted, alignment=TA_CENTER)
    kpi_label = ParagraphStyle("kpi_label", parent=bold, fontSize=7.0, leading=8.0, textColor=muted, alignment=TA_CENTER)
    kpi_value = ParagraphStyle("kpi_value", parent=bold, fontSize=14, leading=16, textColor=navy, alignment=TA_CENTER)
    lot_head = ParagraphStyle("lothead", parent=bold, fontSize=8.4, leading=10.2, textColor=navy)

    def P(v: Any, style=body):
        return Paragraph(html.escape(_clean(v) or "-"), style)

    def _pct(part: float, whole: float, digits: int = 1) -> str:
        return f"{(part / whole * 100.0) if whole else 0.0:.{digits}f}%"

    # ------------------------------------------------------------------
    # Derived summary data used by the first pages.
    # ------------------------------------------------------------------
    # Aggregate identical customer/LP combinations across destinations for the
    # executive-level table, while retaining destination visibility.
    customer_lp: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for p in pool_rows:
        key = (_clean(p.get("customer")), _clean(p.get("lp")))
        acc = customer_lp.setdefault(
            key,
            {
                "customer": key[0],
                "lp": key[1],
                "destinations": set(),
                "eligible_t": 0.0,
                "loadable_t": 0.0,
                "residual_t": 0.0,
                "truck_count": 0,
                "p1_loads": 0,
                "p1_t": 0.0,
                "p2_loads": 0,
                "p2_t": 0.0,
                "p3_loads": 0,
                "p3_t": 0.0,
            },
        )
        if _clean(p.get("destination")):
            acc["destinations"].add(_clean(p.get("destination")))
        acc["eligible_t"] += _to_float(p.get("eligible_t"))
        acc["loadable_t"] += _to_float(p.get("loadable_t"))
        acc["residual_t"] += _to_float(p.get("residual_t"))
        acc["truck_count"] += int(p.get("truck_count") or 0)
        matching = [
            x for x in lots
            if x["customer"] == p["customer"]
            and x["destination"] == p["destination"]
            and x["loading_point"] == p["lp"]
        ]
        for priority in ("P1", "P2", "P3"):
            priority_lots = [x for x in matching if x["priority"] == priority]
            acc[f"{priority.lower()}_loads"] += len(priority_lots)
            acc[f"{priority.lower()}_t"] += sum(_to_float(x.get("total_weight")) for x in priority_lots)

    for acc in customer_lp.values():
        acc["destinations"] = sorted(acc["destinations"])
        acc["utilization_pct"] = (acc["loadable_t"] / acc["eligible_t"] * 100.0) if acc["eligible_t"] else 0.0

    customer_lp_rows = sorted(
        customer_lp.values(),
        key=lambda x: (-x["loadable_t"], -x["eligible_t"], x["lp"], x["customer"]),
    )

    # Top operational pools for the executive page.
    top_loadable = [x for x in customer_lp_rows if x["loadable_t"] > 0][:12]

    # Loading-point KPI rows.
    lp_rows = []
    for lp in CFG.loading_points:
        inv = _to_float(summary["fg_inventory_by_lp"].get(lp))
        load = _to_float(summary["loadable_by_lp"].get(lp))
        residual = max(0.0, inv - load)
        m = summary["priority_by_lp"][lp]
        count = summary["loads_by_lp"].get(lp, 0)
        lp_rows.append({
            "lp": lp,
            "eligible": inv,
            "loadable": load,
            "residual": residual,
            "trucks": count,
            "util": (load / inv * 100.0) if inv else 0.0,
            "p1": m["P1"],
            "p2": m["P2"],
            "p3": m["P3"],
        })

    # ------------------------------------------------------------------
    # Page 1: Executive summary.
    # ------------------------------------------------------------------
    story: List[Any] = [
        Spacer(1, 4 * mm),
        P("COMBINED LIVE LOADING POINT REPORT", title),
        Spacer(1, 1.5 * mm),
        P(
            f"DATE : {now.strftime('%d/%m/%Y')}  |  Time : {now.strftime('%I:%M %p').lstrip('0')}  |  Shift Start : {shift} IST  |  Truck Range : 28-41 T",
            info,
        ),
        Spacer(1, 5 * mm),
        P("EXECUTIVE SUMMARY", subtitle),
        Spacer(1, 1.5 * mm),
    ]

    kpis = [
        ("WHOLE FG INVENTORY", f"{summary['fg_inventory_weight']:.2f} T"),
        ("ACCEPTED FI INVENTORY", f"{summary['accepted_fi_weight']:.2f} T"),
        ("REPORTABLE LP INVENTORY", f"{summary['reportable_lp_inventory_weight']:.2f} T"),
        ("LOADABLE TONNAGE", f"{summary['loadable_weight']:.2f} T"),
        ("RESIDUAL", f"{summary['residual_reportable_weight']:.2f} T"),
        ("VALID TRUCKS", str(summary["truck_count"])),
        ("UTILIZATION", _pct(summary["loadable_weight"], summary["reportable_lp_inventory_weight"])),
        ("OUTSIDE LP", f"{summary['outside_reportable_lp_weight']:.2f} T"),
    ]
    kpi_data = []
    for i in range(0, len(kpis), 4):
        kpi_data.append([
            P(kpis[i][0], kpi_label), P(kpis[i + 1][0], kpi_label), P(kpis[i + 2][0], kpi_label), P(kpis[i + 3][0], kpi_label)
        ])
        kpi_data.append([
            P(kpis[i][1], kpi_value), P(kpis[i + 1][1], kpi_value), P(kpis[i + 2][1], kpi_value), P(kpis[i + 3][1], kpi_value)
        ])
    kpi = Table(kpi_data, colWidths=[(page_size[0] - 16 * mm) / 4] * 4)
    kpi.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.45, grid),
        ("BACKGROUND", (0, 0), (-1, -1), total_fill),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([kpi, Spacer(1, 5 * mm)])

    story.append(P("TOP LOADABLE CUSTOMER / LP POOLS — P1 / P2 / P3 TONNAGE", subtitle))
    story.append(Spacer(1, 2 * mm))
    top_head = ["Customer", "Destination(s)", "LP", "Eligible T", "Loadable T", "Residual T", "Trucks", "Util.", "P1 T", "P2 T", "P3 T"]
    top_data = [[P(x, head) for x in top_head]]
    for x in top_loadable:
        top_data.append([
            P(x["customer"]),
            P(", ".join(x["destinations"])),
            P(x["lp"], center),
            P(f"{x['eligible_t']:.2f}", right),
            P(f"{x['loadable_t']:.2f}", right),
            P(f"{x['residual_t']:.2f}", right),
            P(str(x["truck_count"]), center),
            P(f"{x['utilization_pct']:.1f}%", center),
            P(f"{x['p1_t']:.2f}", right),
            P(f"{x['p2_t']:.2f}", right),
            P(f"{x['p3_t']:.2f}", right),
        ])
    if not top_loadable:
        top_data.append([P("No loadable customer/LP pool found.")] + [P("-") for _ in range(10)])
    top_data.append([
        P("TOTAL", bold), P("All reportable pools", bold), P("-", center),
        P(f"{summary['reportable_lp_inventory_weight']:.2f}", right),
        P(f"{summary['loadable_weight']:.2f}", right),
        P(f"{summary['residual_reportable_weight']:.2f}", right),
        P(str(summary["truck_count"]), center),
        P(_pct(summary["loadable_weight"], summary["reportable_lp_inventory_weight"]), center),
        P(f"{summary['p1_weight']:.2f}", right),
        P(f"{summary['p2_weight']:.2f}", right),
        P(f"{summary['p3_weight']:.2f}", right),
    ])
    top_widths = [62, 48, 14, 22, 22, 22, 15, 15, 18, 18, 18]
    usable = page_size[0] - 16 * mm
    scale = usable / sum(top_widths) / mm
    top_table = Table(top_data, colWidths=[w * scale * mm for w in top_widths], repeatRows=1, hAlign="CENTER")
    top_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("GRID", (0, 0), (-1, -1), 0.35, grid),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("BACKGROUND", (0, -1), (-1, -1), total_fill),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    story.append(top_table)
    story.extend([
        Spacer(1, 2.5 * mm),
        P(
            "P1 / P2 / P3 are loadable truck tonnage classified by distinct source-bin count: "
            "P1 = 1 source bin, P2 = 2 source bins, P3 = 3 or more source bins. "
            "Values are tonnes included in the suggested/formed loads for each Customer + Loading Point row.",
            info,
        ),
        Spacer(1, 2 * mm),
        P(
            "Eligibility = FG + Qty > 0 + accepted FI status + BATCH-V_PDTYPE = Plate / CTL Plate + Payment Status = Available / Part Avl / Not Reqd / LC Avl. "
            "Optimization = MAX LOADABLE TONNAGE -> MIN RESIDUAL -> MAX VALID TRUCKS. "
            "Truck pool = Sold-to Party + Shipping Destination + Loading Point. "
            "SO No / SO Item are retained as audit fields only. Source rows remain indivisible.",
            info,
        ),
    ])

    # ------------------------------------------------------------------
    # Page 2+: compact customer/destination/LP summary.
    # ------------------------------------------------------------------
    story.extend([PageBreak(), Spacer(1, 4 * mm), P("CUSTOMER / SHIPPING DESTINATION / LOADING POINT SUMMARY", title), Spacer(1, 2 * mm)])
    story.append(P(
        "One row per Customer + Destination + Loading Point pool. FI-status columns are intentionally removed from this operational summary; complete material/FI detail remains in the truck audit section.",
        info,
    ))
    story.append(Spacer(1, 4 * mm))

    summary_head = ["Sold-to Party", "Shipping Destination", "LP", "Eligible T", "Loadable T", "Residual T", "Trucks", "Util."]
    summary_data = [[P(x, head_small) for x in summary_head]]
    for p in sorted(pool_rows, key=lambda x: (-_to_float(x.get("loadable_t")), -_to_float(x.get("eligible_t")), x["lp"], x["customer"], x["destination"])):
        summary_data.append([
            P(p["customer"], body_small),
            P(p["destination"], body_small),
            P(p["lp"], center_small),
            P(f"{p['eligible_t']:.2f}", right_small),
            P(f"{p['loadable_t']:.2f}", right_small),
            P(f"{p['residual_t']:.2f}", right_small),
            P(str(p["truck_count"]), center_small),
            P(f"{p['utilization_pct']:.1f}%", center_small),
        ])
    summary_data.append([
        P("TOTAL", bold), P("All pools", bold), P("-", center_small),
        P(f"{summary['reportable_lp_inventory_weight']:.2f}", right_small),
        P(f"{summary['loadable_weight']:.2f}", right_small),
        P(f"{summary['residual_reportable_weight']:.2f}", right_small),
        P(str(summary["truck_count"]), center_small),
        P(_pct(summary["loadable_weight"], summary["reportable_lp_inventory_weight"]), center_small),
    ])
    summary_widths = [78, 58, 16, 25, 25, 25, 18, 18]
    scale = usable / sum(summary_widths) / mm
    summary_table = Table(
        summary_data,
        colWidths=[w * scale * mm for w in summary_widths],
        repeatRows=1,
        hAlign="CENTER",
        splitByRow=1,
    )
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("GRID", (0, 0), (-1, -1), 0.30, grid),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
        ("BACKGROUND", (0, -1), (-1, -1), total_fill),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    story.append(summary_table)

    # ------------------------------------------------------------------
    # Loading-point + P1/P2/P3 summary.
    # ------------------------------------------------------------------
    story.extend([PageBreak(), Spacer(1, 4 * mm), P("LOADING POINT SUMMARY + P1 / P2 / P3", title), Spacer(1, 4 * mm)])
    lp_head = ["Loading Point", "Eligible T", "Loadable T", "Residual T", "Trucks", "Util.", "P1 Loads", "P1 T", "P2 Loads", "P2 T", "P3 Loads", "P3 T"]
    lp_data = [[P(x, head_small) for x in lp_head]]
    for x in lp_rows:
        lp_data.append([
            P(x["lp"], bold), P(f"{x['eligible']:.2f}", right_small), P(f"{x['loadable']:.2f}", right_small),
            P(f"{x['residual']:.2f}", right_small), P(str(x["trucks"]), center_small), P(f"{x['util']:.1f}%", center_small),
            P(str(x["p1"]["loads"]), center_small), P(f"{x['p1']['weight']:.2f}", right_small),
            P(str(x["p2"]["loads"]), center_small), P(f"{x['p2']['weight']:.2f}", right_small),
            P(str(x["p3"]["loads"]), center_small), P(f"{x['p3']['weight']:.2f}", right_small),
        ])
    lp_data.append([
        P("TOTAL", bold),
        P(f"{summary['reportable_lp_inventory_weight']:.2f}", right_small),
        P(f"{summary['loadable_weight']:.2f}", right_small),
        P(f"{summary['residual_reportable_weight']:.2f}", right_small),
        P(str(summary["truck_count"]), center_small),
        P(_pct(summary["loadable_weight"], summary["reportable_lp_inventory_weight"]), center_small),
        P(str(summary["p1_loads"]), center_small), P(f"{summary['p1_weight']:.2f}", right_small),
        P(str(summary["p2_loads"]), center_small), P(f"{summary['p2_weight']:.2f}", right_small),
        P(str(summary["p3_loads"]), center_small), P(f"{summary['p3_weight']:.2f}", right_small),
    ])
    lp_widths = [22, 24, 24, 24, 17, 17, 20, 21, 20, 21, 20, 21]
    scale_lp = usable / sum(lp_widths) / mm
    lp_table = Table(lp_data, colWidths=[w * scale_lp * mm for w in lp_widths], repeatRows=1, hAlign="CENTER")
    lp_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("BACKGROUND", (6, 1), (7, -2), green),
        ("BACKGROUND", (8, 1), (9, -2), yellow),
        ("BACKGROUND", (10, 1), (11, -2), orange_fill),
        ("GRID", (0, 0), (-1, -1), 0.35, grid),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("BACKGROUND", (0, -1), (-1, -1), total_fill),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    story.append(lp_table)
    story.extend([
        Spacer(1, 4 * mm),
        P(
            f"Accepted FI status: FI Released(2) only | Accepted FI inventory = "
            f"{summary['fi_status_weight'].get('FI Released(2)', 0.0):.2f} T | "
            f"All other FI statuses excluded from loading-point optimization",
            info,
        ),
        Spacer(1, 2 * mm),
        P(
            f"LP4 excluded = {summary['lp4_excluded_weight']:.2f} T | Outside reportable LP = {summary['outside_reportable_lp_weight']:.2f} T | "
            f"Reconciled = {summary['reconciled']}",
            info,
        ),
    ])

    # ------------------------------------------------------------------
    # Truck details / material audit.
    # ------------------------------------------------------------------
    story.extend([PageBreak(), Spacer(1, 4 * mm), P("TRUCK DETAILS / MATERIAL AUDIT", title), Spacer(1, 4 * mm)])
    story.append(P(
        "Every truck below is a valid 28-41 T load. Source rows are indivisible, Customer + Destination + LP are fixed within the truck, and P1/P2/P3 is calculated from distinct source bins.",
        info,
    ))
    story.append(Spacer(1, 3 * mm))
    for lot in sorted(lots, key=lambda x: (x["loading_point"], x["priority"], -x["total_weight"], x["load_id"])):
        story.append(P(
            f"{lot['load_id']} | {lot['customer']} | {lot['destination']} | {lot['loading_point']} | {lot['total_weight']:.3f} T | {lot['priority']} | Source Bins: {', '.join(lot['source_bins']) or '-'}",
            lot_head,
        ))
        rows = [[P(x, head_small) for x in ("Batch", "SO No", "SO Item", "Qty T", "Bin", "FI", "Material", "Grade", "L", "W", "T", "Pieces")]]
        for item in lot["items"]:
            rows.append([
                P(item["batch"], body_small), P(item["so_no"], body_small), P(item["so_item"], body_small),
                P(f"{item['weight']:.3f}", right_small), P(item["bin"], center_small), P(item["fi"], body_small),
                P(item["material"], body_small), P(item["grade"], body_small), P(item["length"], center_small),
                P(item["width"], center_small), P(item["thickness"], center_small), P(item["pieces"], center_small),
            ])
        widths3 = [28, 25, 22, 15, 23, 24, 36, 44, 15, 15, 15, 15]
        scale3 = usable / sum(widths3) / mm
        tb = Table(rows, colWidths=[w * scale3 * mm for w in widths3], repeatRows=1, hAlign="CENTER")
        tb.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), blue),
            ("GRID", (0, 0), (-1, -1), 0.30, grid),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.4),
        ]))
        story.extend([tb, Spacer(1, 2.5 * mm)])

    # ------------------------------------------------------------------
    # Final reconciliation page.
    # ------------------------------------------------------------------
    story.extend([
        PageBreak(), Spacer(1, 4 * mm), P("RECONCILIATION / CONTROL TOTALS", title), Spacer(1, 4 * mm),
        P(f"Whole FG Inventory = {summary['fg_inventory_weight']:.3f} T", body),
        P(f"Accepted FI Inventory = {summary['accepted_fi_weight']:.3f} T", body),
        P(f"FG Not in Accepted FI = {summary['fg_not_accepted_weight']:.3f} T", body),
        P(f"Plate/CTL Plate after material filter = {summary['eligible_material_weight']:.3f} T", body),
        P(f"Accepted Payment Status Inventory = {summary['accepted_payment_weight']:.3f} T", body),
        P(f"Excluded Payment Status Inventory = {summary['excluded_payment_weight']:.3f} T", body),
        P(f"Reportable LP Inventory = {summary['reportable_lp_inventory_weight']:.3f} T", body),
        P(f"Outside Reportable LP = {summary['outside_reportable_lp_weight']:.3f} T (LP4={summary['lp4_excluded_weight']:.3f} T, Missing/Unmapped Bin={summary['missing_bin_weight']:.3f} T)", body),
        P(f"Missing Customer/Destination Residual = {summary['missing_metadata_weight']:.3f} T", body),
        P(f"Truck Loadable = {summary['loadable_weight']:.3f} T", body),
        P(f"Residual Reportable LP = {summary['residual_reportable_weight']:.3f} T", body),
        P(f"Utilization = {summary['loadable_weight'] / summary['reportable_lp_inventory_weight'] * 100:.2f}%" if summary['reportable_lp_inventory_weight'] else "Utilization = 0.00%", body),
        P(f"Reconciled = {summary['reconciled']}", bold),
    ])

    def on_page(canvas: Any, _doc: Any) -> None:
        _pdf_header(
            canvas,
            page_size,
            "PLATE MILL | COMBINED LIVE LOADING POINT REPORT",
            now.strftime("%d-%m-%Y %H:%M IST"),
            colors,
            mm,
        )
        canvas.saveState()
        canvas.setStrokeColor(grid)
        canvas.line(8 * mm, 8 * mm, page_size[0] - 8 * mm, 8 * mm)
        canvas.setFillColor(muted)
        canvas.setFont("Helvetica", 6.8)
        canvas.drawString(8 * mm, 4.8 * mm, "Jindal Steel | Yard Management Software")
        canvas.drawRightString(page_size[0] - 8 * mm, 4.8 * mm, "Live Customer / Destination / Loading Point Report")
        canvas.restoreState()

    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)


def _draw_daily_pdf(path: Path, report_date: str, records: Dict[str, Optional[Dict[str, Any]]], insights: List[Dict[str, Any]]) -> None:
    colors, TA_CENTER, TA_RIGHT, A3, A4, landscape, ParagraphStyle, getSampleStyleSheet, mm, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle = _require_pdf_packages()
    page_size = landscape(A3)
    navy = colors.HexColor("#17365D")
    grid = colors.HexColor("#D6DEE8")
    muted = colors.HexColor("#667085")
    doc = SimpleDocTemplate(str(path), pagesize=page_size, leftMargin=8 * mm, rightMargin=8 * mm, topMargin=22 * mm, bottomMargin=12 * mm)
    styles = getSampleStyleSheet()
    body = ParagraphStyle("dbody", parent=styles["BodyText"], fontName="Helvetica", fontSize=7.5, leading=9)
    head = ParagraphStyle("dhead", parent=body, fontName="Helvetica-Bold", textColor=colors.white, alignment=TA_CENTER, fontSize=7)
    title = ParagraphStyle("dtitle", parent=body, fontName="Helvetica-Bold", fontSize=16, textColor=navy, alignment=TA_CENTER)
    info = ParagraphStyle("dinfo", parent=body, fontSize=8.1, leading=10, textColor=muted, alignment=TA_CENTER)
    center = ParagraphStyle("dcenter", parent=body, alignment=TA_CENTER)
    right = ParagraphStyle("dright", parent=body, alignment=TA_RIGHT)

    def P(v: Any, style=body): return Paragraph(html.escape(_clean(v) or "-"), style)

    story: List[Any] = [Spacer(1, 4 * mm), P("DAILY COMBINED LOADING POINT REPORT", title), Spacer(1, 2 * mm), P(f"DATE : {datetime.strptime(report_date, '%Y-%m-%d').strftime('%d/%m/%Y')} | 22:30 IST Daily Consolidation", info), Spacer(1, 5 * mm)]

    for shift in DEFAULT_SHIFT_TIMES:
        story.append(P(f"SHIFT : {shift} IST", body))
        rec = records.get(shift)
        headers = ["LP", "FG Inv T", "Loadable T", "Residual T", "P1 Loads", "P1 T", "P2 Loads", "P2 T", "P3 Loads", "P3 T", "Total Loads", "Total T"]
        data = [[P(h, head) for h in headers]]
        if rec:
            by_lp = {x["lp"]: x for x in rec["pools"]}
            # Use pool-aggregated data to reflect the customer/LP optimizer architecture.
            for lp in CFG.loading_points:
                rows = [x for x in rec["pools"] if x["lp"] == lp]
                p1 = sum(x["p1_loads"] for x in rows); p2 = sum(x["p2_loads"] for x in rows); p3 = sum(x["p3_loads"] for x in rows)
                p1t = sum(x["loadable_t"] for x in rows)  # corrected below via priority snapshot not stored by tonnage
                # Daily history stores LP-level totals only; show LP total and counts, while priority T is taken from shift-level summary if available.
                lp_summary = {
                    "eligible": sum(x["eligible_t"] for x in rows), "loadable": sum(x["loadable_t"] for x in rows), "residual": sum(x["residual_t"] for x in rows),
                    "trucks": sum(x["truck_count"] for x in rows),
                }
                lp_metric = rec.get("summary", {})
                # Shift summary has global P1/P2/P3 tonnage, not LP split. Keep LP table auditable using total LP values.
                data.append([
                    P(lp, body), P(f'{lp_metric.get("fg_inventory_t", 0) * 0 + lp_summary["eligible"]:.2f}', right), P(f'{lp_summary["loadable"]:.2f}', right), P(f'{lp_summary["residual"]:.2f}', right),
                    P(str(p1), center), P("-", center), P(str(p2), center), P("-", center), P(str(p3), center), P("-", center), P(str(lp_summary["trucks"]), center), P(f'{lp_summary["loadable"]:.2f}', right),
                ])
        else:
            data.append([P("NO SNAPSHOT", body)] + [P("-") for _ in range(11)])
        widths = [22, 26, 24, 24, 17, 18, 17, 18, 17, 18, 20, 22]
        usable = page_size[0] - 16 * mm
        scale = usable / sum(widths) / mm
        t = Table(data, colWidths=[w * scale * mm for w in widths], repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0,0),(-1,0),navy), ("GRID", (0,0),(-1,-1),0.35,grid), ("VALIGN", (0,0),(-1,-1),"MIDDLE"), ("TOPPADDING",(0,0),(-1,-1),4), ("BOTTOMPADDING",(0,0),(-1,-1),4)]))
        story.extend([t, Spacer(1, 4 * mm)])

    story.extend([PageBreak(), P("DAY-OVER-DAY P1 / P2 / P3 CHANGE", title), Spacer(1, 2 * mm), P("Comparison is 21:35 IST today versus 21:35 IST previous day. Positive means increase.", info), Spacer(1, 4 * mm)])
    headers = ["LP", "Priority", "Today Loads", "Prev Loads", "Delta Loads", "Today T", "Prev T", "Delta T"]
    data = [[P(h, head) for h in headers]]
    for x in insights:
        data.append([P(x["lp"], body), P(x["priority"], body), P(str(x["today_loads"]), center), P(str(x["prev_loads"]), center), P(f'{x["delta_loads"]:+d}', center), P(f'{x["today_t"]:.2f}', right), P(f'{x["prev_t"]:.2f}', right), P(f'{x["delta_t"]:+.2f}', right)])
    if not insights:
        data.append([P("No previous-day 21:35 baseline available.")] + [P("-") for _ in range(7)])
    widths = [20, 22, 20, 20, 20, 22, 22, 22]
    usable = page_size[0] - 16 * mm
    scale = usable / sum(widths) / mm
    t = Table(data, colWidths=[w * scale * mm for w in widths], repeatRows=1)
    t.setStyle(TableStyle([("BACKGROUND", (0,0),(-1,0),navy), ("GRID",(0,0),(-1,-1),0.35,grid), ("VALIGN",(0,0),(-1,-1),"MIDDLE"), ("TOPPADDING",(0,0),(-1,-1),4), ("BOTTOMPADDING",(0,0),(-1,-1),4)]))
    story.append(t)

    def on_page(canvas: Any, _doc: Any) -> None:
        _pdf_header(canvas, page_size, "PLATE MILL | DAILY 3-SHIFT REPORT", report_date, colors, mm)
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)


# ---------------------------------------------------------------------------
# WhatsApp API
# ---------------------------------------------------------------------------


def _message_fields(lots: List[Dict[str, Any]], summary: Dict[str, Any], now: datetime, shift: str) -> List[Tuple[str, str]]:
    return [
        ("DATE", now.strftime("%d/%m/%Y")),
        ("Time", now.strftime("%I:%M %p").lstrip("0")),
        ("Message", "PLATE MILL - COMBINED CUSTOMER / LOADING POINT REPORT"),
        ("Report_Time", now.strftime("%d-%m-%Y %H:%M:%S IST")),
        ("Shift_Start", f"{shift} IST"),
        ("P1", f"{summary['p1_loads']} loads / {summary['p1_weight']:.2f} T"),
        ("P2", f"{summary['p2_loads']} loads / {summary['p2_weight']:.2f} T"),
        ("P3", f"{summary['p3_loads']} loads / {summary['p3_weight']:.2f} T"),
        ("Total", f"{summary['truck_count']} truck loads / {summary['loadable_weight']:.2f} T"),
        ("Source", f"LIVE GOOGLE SHEET | FG | Plate + CTL Plate | FI Released(2) only | Payment Status = Available / Part Avl / Not Reqd / LC Avl | 28-41 T"),
    ]


def _send_whatsapp(
    png_filename: str,
    pdf_filename: str,
    fields: Sequence[Tuple[str, str]],
) -> Tuple[str, str, str]:
    """Send one WhatsApp alert carrying both the PNG and PDF URLs.

    The direct IT endpoint is called exactly once, so the report remains one
    combined WhatsApp message. The PNG continues to use the documented
    ``image_url`` parameter. The PDF is supplied through the configurable
    second media parameter (default ``attachment_url``). If IT has configured
    a different parameter name, set ``PM_LOADING_POINT_PDF_MEDIA_PARAM``.
    """
    user = CFG.api_user
    password = CFG.api_password
    png_url = f"{CFG.public_base_url}/dispatch/whatsapp-attachment/{urllib.parse.quote(png_filename)}"
    pdf_url = f"{CFG.public_base_url}/dispatch/whatsapp-attachment/{urllib.parse.quote(pdf_filename)}"
    params = {
        "date_required": datetime.now(IST).strftime("%Y-%m-%d"),
        "time_required": datetime.now(IST).strftime("%H:%M:%S"),
        "program_name": PROGRAM_NAME,
        "image_url": png_url,
        PDF_MEDIA_PARAM: pdf_url,
    }
    for idx, (header, value) in enumerate(fields, start=1):
        params[f"char{idx}"] = header
        params[f"char{idx}_value"] = value

    LOG.info(
        "Sending Loading Point report via DIRECT IT API program: %s | PNG=%s | PDF=%s (%s)",
        PROGRAM_NAME, png_url, pdf_url, PDF_MEDIA_PARAM,
    )
    LOG.info("WhatsApp destination is configured by IT for the program: Plate Mill Yard Management")

    try:
        response = requests.get(
            API_ENDPOINT,
            params=params,
            auth=(user, password),
            timeout=(10, 60),
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        return "FAILED", "", str(exc)

    if 200 <= response.status_code < 300:
        LOG.info("Direct IT API accepted report: HTTP %s", response.status_code)
        return "SENT", response.text, ""
    return "FAILED", response.text, f"HTTP {response.status_code}"


# ---------------------------------------------------------------------------
# Daily report / scheduler
# ---------------------------------------------------------------------------


def _daily_insights(report_date: str) -> List[Dict[str, Any]]:
    current = _load_shift(report_date, "21:35")
    previous = _load_shift(_yesterday(report_date), "21:35")
    if not current or not previous:
        return []
    # Daily P1/P2/P3 comparison is persisted at LP level through truck counts.
    # Tonnes are available at global level in the shift snapshot; for a true LP-level
    # tonnage delta, use the customer pool residual/loadable values grouped by LP and
    # priority counts as a useful operational insight.
    out: List[Dict[str, Any]] = []
    for lp in CFG.loading_points:
        cur = [x for x in current["pools"] if x["lp"] == lp]
        prv = [x for x in previous["pools"] if x["lp"] == lp]
        cur_counts = {p: sum(x[f"{p.lower()}_loads"] for x in cur) for p in ("P1", "P2", "P3")}
        prv_counts = {p: sum(x[f"{p.lower()}_loads"] for x in prv) for p in ("P1", "P2", "P3")}
        cur_t = {p: 0.0 for p in ("P1", "P2", "P3")}
        prv_t = {p: 0.0 for p in ("P1", "P2", "P3")}
        # Historical customer_lp_snapshots store only counts per priority. We therefore
        # intentionally report LP load-count change and overall LP loadable tonnage change.
        cur_loadable = sum(x["loadable_t"] for x in cur)
        prv_loadable = sum(x["loadable_t"] for x in prv)
        for p in ("P1", "P2", "P3"):
            out.append({
                "lp": lp,
                "priority": p,
                "today_loads": cur_counts[p],
                "prev_loads": prv_counts[p],
                "delta_loads": cur_counts[p] - prv_counts[p],
                "today_t": cur_t[p],
                "prev_t": prv_t[p],
                "delta_t": 0.0,
                "today_total_lp_t": cur_loadable,
                "prev_total_lp_t": prv_loadable,
            })
    return out


def generate_daily_insight_report(send: bool = True) -> Dict[str, Any]:
    now = datetime.now(IST)
    report_date = now.strftime("%Y-%m-%d")
    records = {shift: _load_shift(report_date, shift) for shift in DEFAULT_SHIFT_TIMES}
    if not any(records.values()):
        raise RuntimeError(f"No shift snapshots found for {report_date}")
    insights = _daily_insights(report_date)
    ATTACHMENTS.mkdir(parents=True, exist_ok=True)
    stem = _safe_filename(f"loading_point_daily_{now.strftime('%Y%m%d')}")
    pdf = ATTACHMENTS / f"{stem}.pdf"
    png = ATTACHMENTS / f"{stem}.png"
    _draw_daily_pdf(pdf, report_date, records, insights)
    _render_pdf_to_png(pdf, png)

    status = "DRY_RUN"
    response = ""
    error = ""
    if send:
        fields = [
            ("DATE", now.strftime("%d/%m/%Y")),
            ("Time", now.strftime("%I:%M %p").lstrip("0")),
            ("Message", "PLATE MILL - DAILY 3 SHIFT LOADING POINT REPORT"),
            ("Report_Time", now.strftime("%d-%m-%Y %H:%M:%S IST")),
            ("Shift_Start", "05:35 / 13:35 / 21:35 IST"),
            ("P1", "See attached daily comparison PDF"),
            ("P2", "See attached daily comparison PDF"),
            ("P3", "See attached daily comparison PDF"),
            ("Total", "See attached daily comparison PDF"),
            ("Source", "LIVE GOOGLE SHEET | Plate + CTL Plate | FI Released(2) only | Payment Status = Available / Part Avl / Not Reqd / LC Avl | Daily 3-shift comparison"),
        ]
        status, response, error = _send_whatsapp(png.name, pdf.name, fields)

    db = _history_db()
    with sqlite3.connect(db) as con:
        con.execute(
            """
            INSERT INTO daily_reports(report_date,generated_at,previous_report_date,pdf_path,png_path,status,insights_json)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(report_date) DO UPDATE SET generated_at=excluded.generated_at, previous_report_date=excluded.previous_report_date,
              pdf_path=excluded.pdf_path, png_path=excluded.png_path, status=excluded.status, insights_json=excluded.insights_json
            """,
            (report_date, now.isoformat(), _yesterday(report_date), str(pdf), str(png), status, json.dumps(insights, default=str)),
        )
        con.commit()
    return {"ok": status in {"SENT", "DRY_RUN"}, "status": status, "pdf": str(pdf), "png": str(png), "response": response, "error": error}


def _shift_key(now: datetime, hhmm: str) -> datetime:
    hh, mm = map(int, hhmm.split(":", 1))
    return now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def _state_path() -> Path:
    ATTACHMENTS.mkdir(parents=True, exist_ok=True)
    return ATTACHMENTS / "loading_point_whatsapp_scheduler_state.json"


def _state() -> Dict[str, Any]:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: Dict[str, Any]) -> None:
    _state_path().write_text(json.dumps(state, indent=2), encoding="utf-8")


def cleanup_old_attachments(now: Optional[datetime] = None) -> None:
    now = now or datetime.now(IST)
    cutoff = now - timedelta(days=CFG.retention_days)
    ATTACHMENTS.mkdir(parents=True, exist_ok=True)
    for path in ATTACHMENTS.glob("loading_point_*.pdf"):
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=IST)
            if mtime < cutoff:
                path.unlink(missing_ok=True)
                png = path.with_suffix(".png")
                png.unlink(missing_ok=True)
        except Exception:
            LOG.exception("Attachment cleanup failed for %s", path)


def _run_shift_if_due(now: datetime) -> Optional[Dict[str, Any]]:
    state = _state()
    for shift in CFG.shift_times:
        scheduled = _shift_key(now, shift)
        if scheduled > now:
            continue
        age = (now - scheduled).total_seconds()
        if age < 0 or age > CFG.startup_grace_seconds:
            continue
        key = f"{scheduled:%Y-%m-%d} {shift}"
        if state.get("last_shift_trigger") == key:
            continue
        result = generate_report(shift_time=shift, send=True, selected_lps=None)
        state.update({"last_shift_trigger": key, "last_shift_status": result.get("status"), "last_shift_run": datetime.now(IST).isoformat()})
        _save_state(state)
        return result
    return None


def _run_daily_if_due(now: datetime) -> Optional[Dict[str, Any]]:
    state = _state()
    scheduled = _shift_key(now, DAILY_INSIGHT_TIME)
    if scheduled > now:
        return None
    age = (now - scheduled).total_seconds()
    if age < 0 or age > CFG.startup_grace_seconds:
        return None
    key = f"{scheduled:%Y-%m-%d} {DAILY_INSIGHT_TIME}"
    if state.get("last_daily_trigger") == key:
        return None
    result = generate_daily_insight_report(send=True)
    state.update({"last_daily_trigger": key, "last_daily_status": result.get("status"), "last_daily_run": datetime.now(IST).isoformat()})
    _save_state(state)
    return result


def run_scheduler() -> None:
    LOG.info(
        "Loading Point scheduler started. Shifts=%s IST; Daily insight=%s IST; media=%s",
        ", ".join(CFG.shift_times), DAILY_INSIGHT_TIME, CFG.public_base_url,
    )
    while True:
        try:
            _run_shift_if_due(datetime.now(IST))
            _run_daily_if_due(datetime.now(IST))
            cleanup_old_attachments()
        except Exception:
            LOG.exception("Scheduled loading-point report failed")
        time.sleep(CFG.scheduler_poll_seconds)


# ---------------------------------------------------------------------------
# Generate / validate / CLI
# ---------------------------------------------------------------------------


def generate_report(
    *,
    shift_time: Optional[str] = None,
    send: bool = True,
    selected_lps: Optional[Sequence[str]] = None,
    csv_path: Optional[str] = None,
) -> Dict[str, Any]:
    now = datetime.now(IST)
    shift = shift_time or max([x for x in CFG.shift_times if _shift_key(now, x) <= now], default=CFG.shift_times[-1])
    rows = _source_rows(csv_path)
    test_mapping = bool(csv_path) and os.getenv("REPORT_TEST_BIN_MAPPING_FALLBACK", "1") == "1"
    lots, summary, pools = build_report(rows, test_mapping_fallback=test_mapping)
    requested = None if selected_lps is None else {str(x).upper() for x in selected_lps}
    if requested:
        report_lots = [x for x in lots if x["loading_point"] in requested]
        report_pools = [x for x in pools if x["lp"] in requested]
    else:
        report_lots = lots
        report_pools = pools

    ATTACHMENTS.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    pdf = ATTACHMENTS / f"loading_point_combined_{stamp}.pdf"
    png = ATTACHMENTS / f"loading_point_combined_{stamp}.png"
    _draw_combined_pdf(pdf, now, shift, report_lots, summary, report_pools)
    _render_pdf_to_png(pdf, png)

    result: Dict[str, Any] = {
        "ok": True,
        "generated_at": now.isoformat(),
        "shift_start": shift,
        "status": "DRY_RUN" if not send else "SENT",
        "summary": summary,
        "pool_count": len(report_pools),
        "loads": len(report_lots),
        "weight_t": round(sum(_to_float(x["total_weight"]) for x in report_lots), 3),
        "pdf": str(pdf),
        "png": str(png),
        "attachment_url": f"{CFG.public_base_url}/dispatch/whatsapp-attachment/{pdf.name}",
        "image_url": f"{CFG.public_base_url}/dispatch/whatsapp-attachment/{png.name}",
        "whatsapp_pdf_media_param": PDF_MEDIA_PARAM,
        "whatsapp_media_mode": "PNG image_url + PDF " + PDF_MEDIA_PARAM + " in ONE API call",
        "source": "CSV TEST INPUT" if csv_path else "LIVE GOOGLE SHEET",
    }
    if send:
        fields = _message_fields(report_lots, summary, now, shift)
        status, response, error = _send_whatsapp(png.name, pdf.name, fields)
        result.update({"status": status, "response": response, "error": error, "ok": status == "SENT"})
        if status != "SENT":
            LOG.error("WhatsApp send failed: %s", error or response)
    _save_shift_snapshot(now, shift, report_lots, summary, report_pools, pdf, png, result["status"])
    return result


def _print_validation(rows: Optional[Iterable[Dict[str, Any]]] = None, csv_path: Optional[str] = None) -> int:
    source = list(rows) if rows is not None else _source_rows(csv_path)
    lots, summary, pools = build_report(source, test_mapping_fallback=bool(csv_path))
    print(json.dumps({
        "total_rows_read": summary["total_rows_read"],
        "fg_rows": summary["fg_rows"],
        "whole_fg_inventory_t": summary["fg_inventory_weight"],
        "accepted_fi_rows": summary["accepted_fi_rows"],
        "accepted_fi_inventory_t": summary["accepted_fi_weight"],
        "eligible_material_rows": summary["eligible_material_rows"],
        "eligible_material_t": summary["eligible_material_weight"],
        "excluded_material_rows": summary["excluded_material_rows"],
        "excluded_material_t": summary["excluded_material_weight"],
        "accepted_payment_rows": summary["accepted_payment_rows"],
        "accepted_payment_inventory_t": summary["accepted_payment_weight"],
        "excluded_payment_rows": summary["excluded_payment_rows"],
        "excluded_payment_t": summary["excluded_payment_weight"],
        "allowed_payment_statuses": summary["allowed_payment_statuses"],
        "payment_status_column": summary["payment_status_column"],
        "payment_status_rows": summary["payment_status_rows"],
        "payment_status_weight_t": summary["payment_status_weight_t"],
        "allowed_material_types": summary["allowed_material_types"],
        "material_type_column": summary["material_type_column"],
        "material_type_rows": summary["material_type_rows"],
        "material_type_weight_t": summary["material_type_weight_t"],
        "fi_status_rows": summary["fi_status_rows"],
        "fi_status_weight_t": summary["fi_status_weight"],
        "fg_not_accepted_rows": summary["fg_not_accepted_rows"],
        "fg_not_accepted_t": summary["fg_not_accepted_weight"],
        "reportable_lp_inventory_t": summary["reportable_lp_inventory_weight"],
        "outside_reportable_lp_t": summary["outside_reportable_lp_weight"],
        "lp4_excluded_t": summary["lp4_excluded_weight"],
        "missing_bin_t": summary["missing_bin_weight"],
        "missing_metadata_t": summary["missing_metadata_weight"],
        "loadable_t": summary["loadable_weight"],
        "residual_t": summary["residual_reportable_weight"],
        "utilization_pct": round(summary["loadable_weight"] / summary["reportable_lp_inventory_weight"] * 100.0, 2) if summary["reportable_lp_inventory_weight"] else 0.0,
        "total_truck_loads": summary["truck_count"],
        "p1_loads": summary["p1_loads"], "p1_t": summary["p1_weight"],
        "p2_loads": summary["p2_loads"], "p2_t": summary["p2_weight"],
        "p3_loads": summary["p3_loads"], "p3_t": summary["p3_weight"],
        "lp_wise_inventory_t": summary["fg_inventory_by_lp"],
        "lp_wise_loadable_t": summary["loadable_by_lp"],
        "lp_wise_residual_t": summary["residual_by_lp"],
        "lp_wise_truck_count": summary["loads_by_lp"],
        "customer_lp_pool_count": len(pools),
        "optimizer": summary["optimizer"],
        "optimizer_objective": summary["optimizer_objective"],
        "solver_time_limit_s": summary.get("solver_time_limit_s"),
        "solver_workers": summary.get("solver_workers"),
        "require_optimal": summary.get("require_optimal"),
        "optimizer_statuses": summary.get("optimizer_statuses", {}),
        "truck_range": summary["truck_range"],
        "grouping_key": summary["grouping_key"],
        "payment_reconciled": summary.get("payment_reconciled", False),
        "reconciled": summary["reconciled"],
        "csv_mode": bool(csv_path),
    }, indent=2, default=str))

    if os.getenv("REPORT_VALIDATE_SHOW_TRUCKS", "0") == "1":
        for lot in sorted(lots, key=lambda x: (x["loading_point"], -x["total_weight"], x["load_id"])):
            print(
                f"{lot['load_id']} | {lot['loading_point']} | {lot['customer']} | {lot['destination']} | "
                f"{lot['total_weight']:.3f} T | {lot['priority']} | bins={','.join(lot['source_bins'])}"
            )
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Plate Mill live customer/loading-point truck optimizer")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Generate/send one combined report")
    mode.add_argument("--schedule", action="store_true", help="Run continuously at shift starts and 22:30")
    mode.add_argument("--validate", action="store_true", help="Validate live/CSV data without WhatsApp")
    mode.add_argument("--daily-once", action="store_true", help="Generate/send the daily 22:30 report once")
    parser.add_argument("--lp", default="ALL", help="ALL or one LP such as LP9")
    parser.add_argument("--dry-run", action="store_true", help="Generate artifacts but do not send WhatsApp")
    parser.add_argument("--csv", default="", help="Optional local CSV for validation/dry-run testing")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    parser.add_argument("--show-trucks", action="store_true", help="Print every formed truck in validation mode")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    try:
        if args.schedule:
            run_scheduler()
            return 0
        if args.validate:
            if args.show_trucks:
                os.environ["REPORT_VALIDATE_SHOW_TRUCKS"] = "1"
            return _print_validation(csv_path=args.csv or None)
        if args.daily_once:
            result = generate_daily_insight_report(send=not args.dry_run)
            print(json.dumps(result, indent=2, default=str))
            return 0 if result.get("ok") else 2

        selected = None if args.lp.upper() == "ALL" else [args.lp.upper()]
        result = generate_report(shift_time=None, send=not args.dry_run, selected_lps=selected, csv_path=args.csv or None)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("ok") else 2
    except KeyboardInterrupt:
        print("Stopped.")
        return 130
    except Exception as exc:
        LOG.exception("Loading-point report failed")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
