from __future__ import annotations

"""Live Customer/Destination/Loading-Point report.

This module deliberately uses the live Sheet as its source and keeps SO/SO_ITEM
as audit fields only.  Pools are optimized independently with one exact CP-SAT
model per Customer + Shipping Destination + Loading Point pool.
"""

import argparse
import csv
import html
import io
import json
import logging
import os
import re
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import requests

LOG = logging.getLogger("loading_point_whatsapp_report")
IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parent
INSTANCE = Path(os.getenv("REPORT_INSTANCE_PATH", str(ROOT / "instance")))
ATTACHMENTS = INSTANCE / "dispatch_whatsapp_attachments"
PUBLIC_BASE_URL = os.getenv("PM_LOADING_POINT_PUBLIC_BASE_URL", "http://172.17.33.125:8026").rstrip("/")
API_ENDPOINT = os.getenv("PM_LOADING_POINT_API_ENDPOINT", "http://172.17.0.15:8100/submit-alert-by-url")
PROGRAM_NAME = "PM_LOADING_POINT/Plate_Mill_Yard_Management/Loading_Point_Report"
LOADING_POINTS = ("LP1", "LP2", "LP3", "LP7", "LP9", "LP11", "LP12", "BWP")
MIN_T, MAX_T = 28.0, 41.0
SCALE = 100
MIN_U, MAX_U = 2800, 4100
ACCEPTED_FI = ("FI Released(2)", "FI Released(1)", "Waiting for FI")
FI_NORM = {re.sub(r"\s+", " ", x).strip().lower(): x for x in ACCEPTED_FI}


@dataclass(frozen=True)
class Config:
    user: str
    password: str
    shifts: Tuple[str, ...] = ("05:35", "13:35", "21:35")


def _s(v: Any) -> str:
    return str(v or "").strip()


def _f(v: Any) -> float:
    try:
        return float(_s(v).replace(",", "") or 0)
    except Exception:
        return 0.0


def _norm(v: Any) -> str:
    return re.sub(r"\s+", " ", _s(v).replace("\u00a0", " ")).strip().lower()


def _key(v: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _s(v).lower())


def _value(row: Dict[str, Any], names: Sequence[str]) -> str:
    lookup = {_key(k): v for k, v in row.items()}
    for name in names:
        value = _s(lookup.get(_key(name)))
        if value:
            return value
    return ""


def _config() -> Config:
    user = _s(os.getenv("PM_LOADING_POINT_API_USER") or os.getenv("WHATSAPP_API_USER"))
    password = _s(os.getenv("PM_LOADING_POINT_API_PASSWORD") or os.getenv("WHATSAPP_API_PASSWORD"))
    if not user or not password:
        raise RuntimeError("PM_LOADING_POINT_API_USER and PM_LOADING_POINT_API_PASSWORD must be configured")
    shifts = tuple(x.strip() for x in os.getenv("REPORT_SHIFT_TIMES", "05:35,13:35,21:35").split(",") if x.strip())
    return Config(user, password, shifts or ("05:35", "13:35", "21:35"))


CFG = _config()


def _fetch_rows() -> List[Dict[str, Any]]:
    """Force a live snapshot using the installed Sheet adapter."""
    try:
        import yard_google_sheets  # type: ignore
        fn = getattr(yard_google_sheets, "fetch_sheet_rows")
        try:
            rows = fn(force_refresh=True, allow_stale=False)
        except TypeError:
            rows = fn()
        if rows:
            return list(rows)
    except Exception as exc:
        LOG.warning("yard_google_sheets refresh failed: %s", exc)
    try:
        import app  # type: ignore
        rows = app.fetch_sheet_rows()
        if rows:
            return list(rows)
    except Exception as exc:
        LOG.warning("app Sheet refresh failed: %s", exc)
    raise RuntimeError("LIVE DATA UNAVAILABLE - REPORT NOT SENT")


def _lp(bin_code: str) -> Optional[str]:
    b = re.sub(r"\s+", "", _s(bin_code).upper())
    try:
        from vehicle_sequencing import map_bin_to_loading_point  # type: ignore
        mapped = _s(map_bin_to_loading_point(b)).upper()
        if mapped in LOADING_POINTS or mapped == "LP4":
            return mapped
    except Exception:
        pass
    if b.startswith("BWP"):
        return "BWP"
    m = re.match(r"^(EF|DE|AC|CTLDE|CTLCD)(\d+)?", b)
    if not m:
        return None
    p, n = m.group(1), int(m.group(2) or 0)
    if p == "EF":
        return "LP1" if 34 <= n <= 40 else "LP2" if 45 <= n <= 54 else "LP3" if 55 <= n <= 67 else None
    if p == "DE":
        return "LP7" if 66 <= n <= 67 else "LP4" if 34 <= n <= 39 else None
    if p == "AC":
        return "LP9" if 66 <= n <= 67 else None
    return "LP11" if p == "CTLDE" else "LP12" if p == "CTLCD" else None


def _item(row: Dict[str, Any], lp: str, fi: str, ordinal: int) -> Dict[str, Any]:
    so = _value(row, ("SO No", "SO Number"))
    soi = _value(row, ("SO_ITEM", "SO Item", "SO Item No"))
    return {
        "row_id": ordinal,
        "bin": re.sub(r"\s+", "", _value(row, ("Batch Storage Bin", "Storage Bin", "Bin"))).upper(),
        "weight": _f(_value(row, ("Qty", "Weight", "Weight T"))),
        "customer": _value(row, ("Sold to party Name", "Sold-to Party")),
        "destination": _value(row, ("Ship to party City", "Shipping Destination")),
        "lp": lp,
        "fi": fi,
        "status": _value(row, ("Status",)),
        "so_no": so,
        "so_item": soi,
        "batch": _value(row, ("Batch", "Batch ID", "PK_Mat_batch")),
        "material": _value(row, ("Material Number", "Material No")),
        "grade": _value(row, ("BATCH-P_EXT_GRADE", "Grade")),
        "length": _value(row, ("BATCH-V_LENGTH", "Length")),
        "width": _value(row, ("BATCH-V_WIDTH", "Width")),
        "thickness": _value(row, ("BATCH-V_THICKNESS", "Thickness")),
        "pieces": _value(row, ("BATCH-V_PIECES", "Pieces")),
    }


def _solve(items: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Optimize the complete pool, never splitting source rows.

    CP-SAT lexicographically maximizes loadable weight, then truck count, then
    a deterministic utilization proxy.  There is intentionally no item-count
    cutoff; larger pools receive the same model and objective.
    """
    if not items:
        return []
    try:
        from ortools.sat.python import cp_model  # type: ignore
    except Exception as exc:
        raise RuntimeError("OR-Tools CP-SAT is required for exact truck optimization") from exc
    weights = [int(round(x["weight"] * SCALE)) for x in items]
    n = len(items)
    total = sum(max(0, x) for x in weights)
    max_trucks = min(n, total // MIN_U)
    if max_trucks <= 0:
        return []
    model = cp_model.CpModel()
    used = [[model.NewBoolVar(f"x_{i}_{j}") for j in range(max_trucks)] for i in range(n)]
    active = [model.NewBoolVar(f"truck_{j}") for j in range(max_trucks)]
    truck_weight = []
    for i in range(n):
        model.Add(sum(used[i]) <= 1)
    for j in range(max_trucks):
        w = sum(used[i][j] * weights[i] for i in range(n))
        truck_weight.append(w)
        model.Add(w <= MAX_U)
        model.Add(w >= MIN_U * active[j])
        for i in range(n):
            model.Add(used[i][j] <= active[j])
    for j in range(max_trucks - 1):
        model.Add(active[j] >= active[j + 1])
    load = sum(truck_weight)
    count = sum(active)
    # The first term dominates count and utilization while preserving exact
    # maximum tonnage. CP-SAT's single objective is deterministic with a stable
    # input order and one worker.
    big = total + 1
    model.Maximize(load * big * big + count * big + load)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = float(os.getenv("REPORT_SOLVE_TIME_LIMIT_S", "120"))
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError("CP-SAT could not find a valid truck allocation")
    out = []
    for j in range(max_trucks):
        members = [items[i] for i in range(n) if solver.Value(used[i][j])]
        if members:
            out.append(members)
    return out


def build_report(rows: Optional[Iterable[Dict[str, Any]]] = None) -> Dict[str, Any]:
    source = list(rows) if rows is not None else _fetch_rows()
    summary: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    whole_fg = accepted = not_accepted = 0.0
    fi_stats = {x: {"rows": 0, "weight": 0.0} for x in ACCEPTED_FI}
    outside = 0.0
    ordinal = 0
    for raw in source:
        if not isinstance(raw, dict) or _norm(_value(raw, ("Status",))) != "fg":
            continue
        qty = _f(_value(raw, ("Qty", "Weight", "Weight T")))
        if qty <= 0:
            continue
        whole_fg += qty
        fi_norm = _norm(_value(raw, ("FI_Rel_text", "FI Rel Text", "FI Release")))
        fi = FI_NORM.get(fi_norm)
        if not fi:
            not_accepted += qty
            continue
        accepted += qty
        fi_stats[fi]["rows"] += 1
        fi_stats[fi]["weight"] += qty
        bin_code = _value(raw, ("Batch Storage Bin", "Storage Bin", "Bin"))
        lp = _lp(bin_code)
        if lp == "LP4" or lp not in LOADING_POINTS:
            outside += qty
            continue
        ordinal += 1
        it = _item(raw, lp, fi, ordinal)
        if not it["customer"] or not it["destination"]:
            outside += qty
            continue
        k = (it["customer"], it["destination"], lp)
        pool = summary.setdefault(k, {"items": [], "fi": {x: 0.0 for x in ACCEPTED_FI}})
        pool["items"].append(it)
        pool["fi"][fi] += qty
    trucks: List[Dict[str, Any]] = []
    pools = []
    for (customer, destination, lp), pool in sorted(summary.items()):
        items = sorted(pool["items"], key=lambda x: (x["batch"], x["material"], x["so_no"], x["so_item"], x["bin"], x["row_id"]))
        formed = _solve(items)
        used = {x["row_id"] for truck in formed for x in truck}
        loadable = sum(sum(x["weight"] for x in t) for t in formed)
        residual = sum(x["weight"] for x in items if x["row_id"] not in used)
        row = {"customer": customer, "destination": destination, "lp": lp, "items": items, "trucks": formed,
               "fi": pool["fi"], "eligible_t": sum(x["weight"] for x in items), "loadable_t": loadable,
               "residual_t": residual}
        pools.append(row)
        for members in formed:
            bins = sorted({x["bin"] for x in members if x["bin"]})
            trucks.append({"id": f"{lp}-{len(trucks)+1:04d}", "customer": customer, "destination": destination,
                           "lp": lp, "items": members, "weight": sum(x["weight"] for x in members),
                           "bins": bins, "priority": "P1" if len(bins) <= 1 else "P2" if len(bins) == 2 else "P3"})
    reportable = sum(x["eligible_t"] for x in pools)
    loadable = sum(x["loadable_t"] for x in pools)
    if abs(whole_fg - (accepted + not_accepted)) > .01 or abs(accepted - (reportable + outside)) > .01 or abs(reportable - (loadable + sum(x["residual_t"] for x in pools))) > .01:
        raise RuntimeError("Inventory reconciliation failed; report will NOT be sent")
    p = {x: [t for t in trucks if t["priority"] == x] for x in ("P1", "P2", "P3")}
    return {"pools": pools, "trucks": trucks, "whole_fg_t": round(whole_fg, 3), "accepted_fi_t": round(accepted, 3),
            "not_accepted_fi_t": round(not_accepted, 3), "outside_reportable_t": round(outside, 3),
            "reportable_t": round(reportable, 3), "loadable_t": round(loadable, 3), "residual_t": round(reportable-loadable, 3),
            "utilization_pct": round(loadable/reportable*100, 2) if reportable else 0.0, "fi_stats": fi_stats,
            "p1": p["P1"], "p2": p["P2"], "p3": p["P3"], "reconciled": True,
            "objective": "MAX LOADABLE TONNAGE; THEN MIN RESIDUAL; THEN MAX TRUCK COUNT; THEN MAX UTILIZATION"}


def _pdf(report: Dict[str, Any], path: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A3, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, PageBreak
    styles = getSampleStyleSheet(); page = landscape(A3); doc = SimpleDocTemplate(str(path), pagesize=page, leftMargin=8*mm, rightMargin=8*mm, topMargin=16*mm, bottomMargin=10*mm)
    def P(v, style=styles["BodyText"]): return Paragraph(html.escape(_s(v) or "-"), style)
    navy = colors.HexColor("#17365D")
    story = [P("CUSTOMER / DESTINATION / LOADING POINT REPORT", styles["Title"]), P(f"Generated: {datetime.now(IST).strftime('%d/%m/%Y %I:%M %p')} IST | Source: LIVE GOOGLE SHEET | Status=FG | FI: {' + '.join(ACCEPTED_FI)} | Truck: 28-41 T"), Spacer(1, 4*mm)]
    heads = ["Sold-to Party","Shipping Destination","LP","Eligible FG T","FI Released(2) T","FI Released(1) T","Waiting for FI T","Truck Loadable T","Residual T","Trucks"]
    data = [[P(x, styles["Heading4"]) for x in heads]]
    for x in report["pools"]:
        data.append([P(x["customer"]),P(x["destination"]),P(x["lp"]),P(f'{x["eligible_t"]:.2f}'),P(f'{x["fi"][ACCEPTED_FI[0]]:.2f}'),P(f'{x["fi"][ACCEPTED_FI[1]]:.2f}'),P(f'{x["fi"][ACCEPTED_FI[2]]:.2f}'),P(f'{x["loadable_t"]:.2f}'),P(f'{x["residual_t"]:.2f}'),P(len(x["trucks"]))])
    data.append([P("TOTAL"),P(""),P(""),P(f'{report["reportable_t"]:.2f}'),P(f'{report["fi_stats"][ACCEPTED_FI[0]]["weight"]:.2f}'),P(f'{report["fi_stats"][ACCEPTED_FI[1]]["weight"]:.2f}'),P(f'{report["fi_stats"][ACCEPTED_FI[2]]["weight"]:.2f}'),P(f'{report["loadable_t"]:.2f}'),P(f'{report["residual_t"]:.2f}'),P(len(report["trucks"]))])
    table=Table(data, repeatRows=1, colWidths=[48*mm,36*mm,14*mm,22*mm,25*mm,25*mm,25*mm,25*mm,22*mm,18*mm]); table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),navy),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),.4,colors.grey),("BACKGROUND",(0,-1),(-1,-1),colors.HexColor("#EAF0F6"))])); story += [table, Spacer(1,5*mm), P(f'Whole FG: {report["whole_fg_t"]:.2f} T | Accepted FI: {report["accepted_fi_t"]:.2f} T | Outside LP: {report["outside_reportable_t"]:.2f} T | Loadable: {report["loadable_t"]:.2f} T | Residual: {report["residual_t"]:.2f} T | Utilization: {report["utilization_pct"]:.2f}%'), PageBreak(), P("TRUCK DETAILS", styles["Title"])]
    for t in report["trucks"]:
        story.append(P(f'{t["id"]} | {t["customer"]} | {t["destination"]} | {t["lp"]} | {t["weight"]:.3f} T | {t["priority"]} | {", ".join(t["bins"])}', styles["Heading4"]))
        rows=[[P(x) for x in ("SO No","SO Item","Batch","Material","Qty","Bin","FI","Grade","Thickness","Width","Length","Pieces")]]
        rows += [[P(i[k]) for k in ("so_no","so_item","batch","material","weight","bin","fi","grade","thickness","width","length","pieces")] for i in t["items"]]
        tb=Table(rows, repeatRows=1); tb.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),navy),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),.3,colors.grey)])); story += [tb, Spacer(1,3*mm)]
    doc.build(story)


def _fields(report: Dict[str, Any], now: datetime) -> List[Tuple[str,str]]:
    return [("DATE",now.strftime("%d/%m/%Y")),("Time",now.strftime("%I:%M %p").lstrip("0")),("Message","PLATE MILL - COMBINED LIVE LOADING POINT REPORT"),("Report_Time",now.strftime("%d-%m-%Y %H:%M:%S IST")),("Shift_Start","LIVE"),("P1",f'{len(report["p1"])} loads / {sum(x["weight"] for x in report["p1"]):.2f} T'),("P2",f'{len(report["p2"])} loads / {sum(x["weight"] for x in report["p2"]):.2f} T'),("P3",f'{len(report["p3"])} loads / {sum(x["weight"] for x in report["p3"]):.2f} T'),("Total",f'{len(report["trucks"])} truck loads / {report["loadable_t"]:.2f} T'),("Source",f'LIVE GOOGLE SHEET | FG | {" + ".join(ACCEPTED_FI)} | 28-41 T')]


def generate(send: bool = True) -> Dict[str, Any]:
    report = build_report(); ATTACHMENTS.mkdir(parents=True, exist_ok=True); stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S"); pdf=ATTACHMENTS/f"loading_point_combined_{stamp}.pdf"; _pdf(report,pdf); png=pdf.with_suffix(".png")
    try:
        import fitz  # type: ignore
        d=fitz.open(str(pdf)); pix=d[0].get_pixmap(matrix=fitz.Matrix(2,2), alpha=False); pix.save(str(png)); d.close()
    except Exception as exc: raise RuntimeError("PyMuPDF is required to create the WhatsApp PNG") from exc
    result={"ok":True,"status":"DRY_RUN","report":report,"pdf":str(pdf),"png":str(png)}
    if send:
        params={"date_required":datetime.now(IST).strftime("%Y-%m-%d"),"time_required":datetime.now(IST).strftime("%H:%M:%S"),"program_name":PROGRAM_NAME,"image_url":f"{PUBLIC_BASE_URL}/dispatch/whatsapp-attachment/{urllib.parse.quote(png.name)}"}
        for i,(h,v) in enumerate(_fields(report,datetime.now(IST)),1): params[f"char{i}"]=h; params[f"char{i}_value"]=v
        r=requests.get(API_ENDPOINT,params=params,auth=(CFG.user,CFG.password),timeout=(10,60)); result.update({"status":"SENT" if 200<=r.status_code<300 else "FAILED","response":r.text}); result["ok"]=result["status"]=="SENT"
    return result


def main() -> int:
    ap=argparse.ArgumentParser(); ap.add_argument("--once",action="store_true"); ap.add_argument("--dry-run",action="store_true"); ap.add_argument("--validate",action="store_true"); ap.add_argument("--lp",default="ALL"); ap.add_argument("--schedule",action="store_true"); args=ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    try:
        if args.schedule:
            while True:
                now=datetime.now(IST)
                if now.strftime("%H:%M") in CFG.shifts: generate(True); time.sleep(61)
                else: time.sleep(15)
        result=generate(not args.dry_run); print(json.dumps(result,indent=2,default=str)); return 0 if result["ok"] else 2
    except Exception as exc:
        LOG.exception("Loading-point report failed"); print(f"ERROR: {exc}"); return 1


if __name__ == "__main__": raise SystemExit(main())
