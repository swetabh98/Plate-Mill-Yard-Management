from __future__ import annotations

import os
from datetime import datetime
from io import BytesIO
from typing import Any, Dict, List

from flask import abort, jsonify, redirect, render_template, request, send_file, session, url_for

import alerts
import alerts1


AGING_ORDER = [
    ("WIP_black", "WIP BLACK", "Black", "WIP stock older than configured black threshold"),
    ("FG_red", "FG RED", "Red", "Finished goods older than configured red threshold"),
    ("FG_yellow", "FG YELLOW", "Yellow", "Finished goods older than configured yellow threshold"),
    ("WIP_red", "WIP RED", "Red", "WIP stock older than configured red threshold"),
    ("WIP_yellow", "WIP YELLOW", "Yellow", "WIP stock older than configured yellow threshold"),
]

AGING_COLUMNS = ["ID", "Type", "Status", "Age(d)", "Bin", "Customer", "Weight", "Since"]

DISPATCH_COLUMNS = [
    "Material_Status",
    "Batch",
    "SLocation",
    "BinNo",
    "V_THICKNESS",
    "V_WIDTH",
    "V_LENGTH",
    "V_PIECES",
    "Qty",
    "V_EXT_GRADE",
    "SO No",
    "SO_ITEM",
    "SoldToParty",
    "CustomerName",
    "Shiping Destination",
    "Aging Days",
    "Unres. Stock",
    "Bal2Bill",
    "Dispatchable from Bal2Bill",
    "Party Trnsp/Co. Trnsp",
    "Sold to party",
    "Ship to party",
    "Payment Status",
    "Del. Block",
    "Planning Material",
    "QUALITYREMARK",
    "Material",
    "Sold-to Party Code",
]


def _login_required_json() -> bool:
    return not bool(session.get("user_id"))


def _require_login_for_page():
    if not session.get("user_id"):
        return redirect(url_for("login"))
    return None


def _generated_at() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        if isinstance(v, (int, float)):
            return float(v)
        s = str(v).strip().replace(",", "")
        if not s or s.lower() == "null":
            return default
        return float(s)
    except Exception:
        return default


def _fmt_mt(v: Any) -> str:
    try:
        return f"{float(v):,.2f}"
    except Exception:
        return "0.00"


def _alert_row_to_list(row: Any) -> List[Any]:
    return [
        getattr(row, "plate_id", ""),
        getattr(row, "item_type", ""),
        getattr(row, "status", ""),
        getattr(row, "age_days", ""),
        getattr(row, "bin", ""),
        getattr(row, "customer", ""),
        getattr(row, "weight", ""),
        getattr(row, "since_iso", ""),
    ]


def _dispatch_row_to_list(row: Any) -> List[Any]:
    return [
        getattr(row, "material_status", ""),
        getattr(row, "batch", ""),
        getattr(row, "slocation", ""),
        getattr(row, "bin_no", ""),
        getattr(row, "v_thickness", ""),
        getattr(row, "v_width", ""),
        getattr(row, "v_length", ""),
        getattr(row, "v_pieces", ""),
        getattr(row, "qty", ""),
        getattr(row, "v_ext_grade", ""),
        getattr(row, "so_no", ""),
        getattr(row, "so_item", ""),
        getattr(row, "sold_to_party", ""),
        getattr(row, "customer_name", ""),
        getattr(row, "shipping_destination", ""),
        getattr(row, "aging_days", ""),
        getattr(row, "unres_stock", ""),
        getattr(row, "bal2bill", ""),
        getattr(row, "dispatchable_from_bal2bill", ""),
        getattr(row, "party_trnsp_co_trnsp", ""),
        getattr(row, "sold_to_party_2", ""),
        getattr(row, "ship_to_party", ""),
        getattr(row, "payment_status", ""),
        getattr(row, "del_block", ""),
        getattr(row, "planning_material", ""),
        getattr(row, "qualityremark", ""),
        getattr(row, "material", ""),
        getattr(row, "sold_to_party_code", ""),
    ]


def _sum_alert_weight(rows: List[Any]) -> float:
    total = 0.0
    for row in rows:
        total += _safe_float(getattr(row, "weight", 0), 0.0)
    return total


def _build_aging_preview(engine) -> Dict[str, Any]:
    rows = alerts.fetch_yard_items(engine)
    buckets = alerts.build_alerts(rows)

    fg_red = len(buckets.get("FG_red", []))
    fg_yellow = len(buckets.get("FG_yellow", []))
    wip_black = len(buckets.get("WIP_black", []))
    wip_red = len(buckets.get("WIP_red", []))
    wip_yellow = len(buckets.get("WIP_yellow", []))

    fg_red_w = _sum_alert_weight(buckets.get("FG_red", []))
    fg_yellow_w = _sum_alert_weight(buckets.get("FG_yellow", []))
    wip_black_w = _sum_alert_weight(buckets.get("WIP_black", []))
    wip_red_w = _sum_alert_weight(buckets.get("WIP_red", []))
    wip_yellow_w = _sum_alert_weight(buckets.get("WIP_yellow", []))

    total_red = fg_red + wip_red
    total_yellow = fg_yellow + wip_yellow
    total_rows = wip_black + total_red + total_yellow

    summary_rows = [
        ["Report", alerts.ALERT_TITLE],
        ["Generated", _generated_at()],
        ["Total rows", total_rows],
        ["TOTAL BLACK (WIP)", wip_black],
        ["TOTAL BLACK (WIP) Weight", f"{_fmt_mt(wip_black_w)} MT"],
        ["TOTAL RED", total_red],
        ["TOTAL RED Weight", f"{_fmt_mt(fg_red_w + wip_red_w)} MT"],
        ["TOTAL YELLOW", total_yellow],
        ["TOTAL YELLOW Weight", f"{_fmt_mt(fg_yellow_w + wip_yellow_w)} MT"],
        ["FG RED", fg_red],
        ["FG YELLOW", fg_yellow],
        ["WIP BLACK", wip_black],
        ["WIP RED", wip_red],
        ["WIP YELLOW", wip_yellow],
        ["FG Rule", f"FG >{alerts.FG_YELLOW_DAYS}d = Yellow, >{alerts.FG_RED_DAYS}d = Red"],
        ["WIP Rule", f"WIP >{alerts.WIP_YELLOW_DAYS}d = Yellow, >{alerts.WIP_RED_DAYS}d = Red, >{alerts.WIP_BLACK_DAYS}d = Black"],
    ]

    sheets = [
        {
            "name": "SUMMARY",
            "title": "Summary",
            "columns": ["Metric", "Value"],
            "rows": summary_rows,
        }
    ]

    cards = [
        {"label": "Total Black (WIP)", "value": wip_black, "sub": f"{_fmt_mt(wip_black_w)} MT", "tone": "black"},
        {"label": "Total Red", "value": total_red, "sub": f"{_fmt_mt(fg_red_w + wip_red_w)} MT", "tone": "red"},
        {"label": "Total Yellow", "value": total_yellow, "sub": f"{_fmt_mt(fg_yellow_w + wip_yellow_w)} MT", "tone": "yellow"},
        {"label": "Rows in Report", "value": total_rows, "sub": "All alert rows", "tone": "blue"},
    ]

    for key, sheet_name, level, description in AGING_ORDER:
        bucket_rows = buckets.get(key, [])
        sheets.append(
            {
                "name": sheet_name,
                "title": sheet_name.replace("_", " "),
                "description": description,
                "level": level,
                "columns": AGING_COLUMNS,
                "rows": [_alert_row_to_list(r) for r in bucket_rows],
            }
        )

    return {
        "ok": True,
        "kind": "aging",
        "title": alerts.ALERT_TITLE,
        "generated_at": _generated_at(),
        "source": "alerts.py",
        "cards": cards,
        "sheets": sheets,
        "download_url": url_for("download_aging_report"),
    }


def _build_dispatchable_preview() -> Dict[str, Any]:
    rows = alerts1.build_dispatchable_rows_from_sheet(alerts1.GOOGLE_SHEET_CSV_URL)
    total_rows = len(rows)
    total_qty = alerts1._sum_qty(rows)
    total_dispatchable = sum(int(getattr(r, "dispatchable_from_bal2bill", 0) or 0) for r in rows)

    summary_rows = [
        ["Report", alerts1.ALERT_TITLE],
        ["Generated", _generated_at()],
        ["Source", "Google Sheet"],
        ["Filtered statuses", "Finished Status, TPI completed"],
        ["Rows in report", total_rows],
        ["Total Qty", f"{_fmt_mt(total_qty)} MT"],
        ["Total Dispatchable from Bal2Bill", f"{total_dispatchable} Nos."],
    ]

    cards = [
        {"label": "Rows Included", "value": total_rows, "sub": "Finished Status and TPI completed", "tone": "blue"},
        {"label": "Total Qty", "value": _fmt_mt(total_qty), "sub": "MT", "tone": "green"},
        {"label": "Dispatchable Qty", "value": total_dispatchable, "sub": "Nos.", "tone": "orange"},
    ]

    sheets = [
        {
            "name": "SUMMARY",
            "title": "Summary",
            "columns": ["Metric", "Value"],
            "rows": summary_rows,
        },
        {
            "name": "DISPATCHABLE_REPORT",
            "title": "Dispatchable Report",
            "description": "Rows matching the dispatchable stock rules from alerts1.py",
            "columns": DISPATCH_COLUMNS,
            "rows": [_dispatch_row_to_list(r) for r in rows],
        },
    ]

    return {
        "ok": True,
        "kind": "dispatchable",
        "title": alerts1.ALERT_TITLE,
        "generated_at": _generated_at(),
        "source": "alerts1.py",
        "cards": cards,
        "sheets": sheets,
        "download_url": url_for("download_dispatchable_report"),
    }


def register_reports_routes(app, helpers):
    engine = helpers["engine"]

    @app.get("/reports", endpoint="reports_page")
    def reports_page():
        login_redirect = _require_login_for_page()
        if login_redirect:
            return login_redirect
        return render_template("reports.html")

    @app.get("/api/reports/aging", endpoint="api_aging_report")
    def api_aging_report():
        if _login_required_json():
            return jsonify({"ok": False, "error": "Login required."}), 401
        try:
            return jsonify(_build_aging_preview(engine))
        except Exception as exc:
            app.logger.exception("Aging stock report generation failed")
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.get("/api/reports/dispatchable", endpoint="api_dispatchable_report")
    def api_dispatchable_report():
        if _login_required_json():
            return jsonify({"ok": False, "error": "Login required."}), 401
        try:
            return jsonify(_build_dispatchable_preview())
        except Exception as exc:
            app.logger.exception("Dispatchable stock report generation failed")
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.get("/api/reports/aging/download", endpoint="download_aging_report")
    def download_aging_report():
        if not session.get("user_id"):
            abort(401)
        rows = alerts.fetch_yard_items(engine)
        buckets = alerts.build_alerts(rows)
        xlsx_bytes = alerts.build_excel_bytes(buckets)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        filename = f"Yard_Aging_Details_{stamp}.xlsx"
        return send_file(
            BytesIO(xlsx_bytes),
            as_attachment=True,
            download_name=filename,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.get("/api/reports/dispatchable/download", endpoint="download_dispatchable_report")
    def download_dispatchable_report():
        if not session.get("user_id"):
            abort(401)
        rows = alerts1.build_dispatchable_rows_from_sheet(alerts1.GOOGLE_SHEET_CSV_URL)
        xlsx_bytes = alerts1.build_excel_bytes(rows)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        filename = f"Dispatchable_Stock_Report_{stamp}.xlsx"
        return send_file(
            BytesIO(xlsx_bytes),
            as_attachment=True,
            download_name=filename,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
