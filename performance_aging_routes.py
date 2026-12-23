from __future__ import annotations

import json
import re
import time
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from flask import jsonify, render_template
from sqlalchemy import text

import yard_google_sheets


# -----------------------------------------------------------------------------
# Operational targets from Gilani Sir meeting points
# -----------------------------------------------------------------------------
WIP_TARGET_DAYS = 5
FG_TARGET_DAYS = 7
VEHICLE_TAT_TARGET_MINUTES = 120
ROLLING_FINISH_TARGET_DAYS = 5
ROLLING_DISPATCH_TARGET_DAYS = 7
DEFAULT_DISPATCH_CAPACITY_TONS = 800.0

IST_TZ = timezone(timedelta(hours=5, minutes=30))

# Match material_status_routes.py: only "Finished Status" is treated as FG.
# Any other non-blank Material_Status is WIP. Blank Material_Status is BLANK.
FG_STATUSES = {"finished status"}
DISPATCH_MVTS = {"601", "641"}
ADDED_MVTS = {"101"}
ALLOWED_BIN_PREFIXES = {"EF", "AC", "CD", "DE", "CTL", "BWP"}

RESPONSE_CACHE_SECONDS = 60

QUALITY_BAD_TOKENS = {
    "reject", "rejected", "defect", "defective", "rework", "scrap", "hold",
    "quality issue", "quality hold", "not ok", "nok", "fail", "failed",
}


# -----------------------------------------------------------------------------
# Route registration
# -----------------------------------------------------------------------------
def register_performance_aging_routes(app, helpers):
    engine = helpers["engine"]
    _exec = helpers.get("_exec") or (lambda con, sql, params=None: con.execute(text(sql), params or {}))
    response_cache: dict[str, Any] = {"key": None, "data": None}
    response_cache_lock = threading.Lock()
    sheet_rows_cache: dict[str, Any] = {"at": 0.0, "rows": None, "error": None, "refreshing": False}
    sheet_refresh_lock = threading.Lock()

    # ---------------------------------------------------------------------
    # Generic helpers
    # ---------------------------------------------------------------------
    def table_exists(con, table_name: str) -> bool:
        row = con.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() AND table_type='BASE TABLE' AND table_name=:name"),
            {"name": table_name},
        ).fetchone()
        return row is not None

    def table_columns(con, table_name: str) -> set[str]:
        if not table_exists(con, table_name):
            return set()
        return {row[1] for row in con.execute(text("SELECT ordinal_position-1, column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=:table_name ORDER BY ordinal_position"), {"table_name": table_name}).fetchall()}

    def add_missing_columns(con, table_name: str, required_columns: dict[str, str]) -> None:
        existing = table_columns(con, table_name)
        for column_name, column_type in required_columns.items():
            if column_name not in existing:
                con.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))

    def normalize_text(value: Any) -> str:
        if value is None:
            return ""
        return " ".join(str(value).strip().split())

    def normalize_key(value: Any) -> str:
        if value is None:
            return ""
        return re.sub(r"[^a-z0-9]+", "", str(value).strip().lower())

    def clean_code(value: Any) -> str:
        return normalize_text(value).upper()

    def normalize_status(value: Any) -> str:
        return normalize_text(value)

    def safe_float(value: Any) -> float:
        if value is None:
            return 0.0
        try:
            if isinstance(value, (int, float)):
                return float(value)
            s = str(value).strip()
            if not s:
                return 0.0
            s = s.replace(",", "")
            s = s.replace("MT", "").replace("mt", "")
            s = s.replace("TON", "").replace("Ton", "").replace("ton", "")
            match = re.search(r"-?\d+(?:\.\d+)?", s)
            return float(match.group(0)) if match else 0.0
        except Exception:
            return 0.0

    def parse_dt(value: Any) -> datetime | None:
        if value is None:
            return None
        raw = str(value).strip()
        if not raw:
            return None

        try:
            serial = float(raw)
            if 20000 <= serial <= 80000:
                return datetime(1899, 12, 30, tzinfo=IST_TZ) + timedelta(days=serial)
        except Exception:
            pass

        try:
            iso = raw.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST_TZ)
            return dt.astimezone(IST_TZ)
        except Exception:
            pass

        formats = [
            "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
            "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y",
            "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
            "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
            "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y",
            "%d %b %Y %H:%M:%S", "%d %b %Y %H:%M", "%d %b %Y",
        ]
        for fmt in formats:
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=IST_TZ)
            except Exception:
                continue
        return None

    def iso_ist(dt: datetime | None = None) -> str:
        if dt is None:
            dt = datetime.now(IST_TZ)
        return dt.astimezone(IST_TZ).replace(microsecond=0).isoformat()

    def first_nonempty(*values: Any) -> str:
        for value in values:
            if value is None:
                continue
            s = str(value).strip()
            if s and s.lower() not in {"none", "null", "nan"}:
                return s
        return ""

    def get_value(row: dict[str, Any], *names: str) -> str:
        if not row:
            return ""

        normalized_row = {normalize_key(k): v for k, v in row.items()}
        for name in names:
            key = normalize_key(name)
            if key in normalized_row and normalized_row[key] is not None:
                return str(normalized_row[key]).strip()
        return ""

    def get_bin_family(batch_storage_bin: str) -> str:
        raw = clean_code(batch_storage_bin)
        if not raw:
            return ""
        for prefix in sorted(ALLOWED_BIN_PREFIXES, key=len, reverse=True):
            if raw.startswith(prefix):
                return prefix
        return ""

    def is_allowed_primary_bin(batch_storage_bin: str) -> bool:
        return get_bin_family(batch_storage_bin) in ALLOWED_BIN_PREFIXES

    def category_from_material_status(material_status: str) -> str:
        status = normalize_status(material_status)
        if not status:
            return "BLANK"
        if status.lower() in FG_STATUSES:
            return "FG"
        return "WIP"

    def is_fi_cleared(value: Any) -> bool:
        s = normalize_text(value).lower()
        if not s:
            return False
        blocked_tokens = ["pending", "hold", "not", "unclear", "not clear", "not cleared"]
        if any(token in s for token in blocked_tokens):
            return False
        cleared_tokens = ["fi-2", "fi 2", "fi2", "released", "clear", "cleared", "ok", "approved"]
        return any(token in s for token in cleared_tokens)

    def make_material_key(item: dict[str, Any]) -> str:
        key_parts = [
            item.get("pk_mat_batch", ""),
            item.get("so_item", ""),
            item.get("batch", ""),
            item.get("material_number", ""),
            item.get("slocation", ""),
            item.get("batch_storage_bin", ""),
        ]
        key = "|".join(clean_code(x) for x in key_parts)
        return key if key.strip("|") else f"ROW-{item.get('source_row_index', '')}"

    def make_identity_key(item: dict[str, Any]) -> str:
        return clean_code(
            first_nonempty(
                item.get("batch"),
                item.get("pk_mat_batch"),
                item.get("material_number"),
                item.get("material_key"),
                item.get("row_unique_key"),
            )
        )

    # ---------------------------------------------------------------------
    # Google Sheet loading through yard_google_sheets.py
    # ---------------------------------------------------------------------
    def _sheet_refresh_worker() -> None:
        try:
            from yard_google_sheets import fetch_sheet_rows
            rows = list(fetch_sheet_rows() or [])
            with sheet_refresh_lock:
                sheet_rows_cache["rows"] = rows
                sheet_rows_cache["at"] = time.time()
                sheet_rows_cache["error"] = None
                sheet_rows_cache["refreshing"] = False
                # A fresh sheet snapshot should be used on the next auto-refresh.
                response_cache["data"] = None
                response_cache["at"] = 0.0
        except Exception as exc:
            with sheet_refresh_lock:
                sheet_rows_cache["error"] = str(exc)
                sheet_rows_cache["refreshing"] = False

    def trigger_sheet_refresh() -> None:
        with sheet_refresh_lock:
            if sheet_rows_cache.get("refreshing"):
                return
            sheet_rows_cache["refreshing"] = True
        threading.Thread(
            target=_sheet_refresh_worker,
            name="planning_performance_sheet_refresh",
            daemon=True,
        ).start()

    def fetch_google_sheet_rows() -> tuple[list[dict[str, Any]], str | None]:
        """Return cached sheet rows immediately and refresh the live sheet in background.

        This keeps the dashboard request fast. A direct Google Sheet download can
        take 30-60 seconds on a slow network, so page requests must never wait
        for that live download. The first request uses the latest database
        snapshot if no sheet cache exists yet; a background thread refreshes the
        real Google Sheet data for the next auto-refresh.
        """
        now_ts = time.time()
        rows = sheet_rows_cache.get("rows")
        cache_at = float(sheet_rows_cache.get("at") or 0.0)
        error = sheet_rows_cache.get("error")

        if rows is not None:
            if now_ts - cache_at >= RESPONSE_CACHE_SECONDS:
                trigger_sheet_refresh()
            return list(rows), error

        trigger_sheet_refresh()
        return [], "Live Google Sheet refresh is running in background; serving latest local snapshot now."

    def row_to_sheet_item(row: dict[str, Any], index: int) -> dict[str, Any] | None:
        pk_mat_batch = get_value(row, "PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH")
        so_item = get_value(row, "SO_ITEM", "SO Item", "SOITEM")
        so_no = get_value(row, "SO No", "SO_No", "SONo", "SO_NO", "SO Number")
        batch = get_value(row, "Batch", "Batch No", "Batch_No", "BATCH")
        material_number = get_value(row, "Material Number", "Material_Number", "MATERIAL_NUMBER", "Material No", "Material")
        qty = safe_float(get_value(row, "Qty", "Qty(Wt)", "Qty Wt", "Quantity", "Weight", "V_WEIGHT", "Unres. Stock"))
        status_column_value = get_value(row, "Status")
        slocation = get_value(row, "SLocation", "S Location", "Storage Location", "SLOCATION")
        batch_storage_bin = get_value(row, "Batch Storage Bin", "Batch_Storage_Bin", "Storage Bin", "Bin", "BIN", "BinNo")
        time_raw = get_value(row, "TimeOfEntry", "Time Of Entry", "Entry Time", "Timestamp", "Created At", "Last Updated", "Updated At")
        entry_dt = parse_dt(time_raw)
        material_status = normalize_status(get_value(row, "Material_Status", "Material Status", "MATERIAL_STATUS"))
        mvt = clean_code(get_value(row, "MVT"))

        item = {
            "pk_mat_batch": pk_mat_batch,
            "so_item": so_item,
            "so_no": so_no,
            "batch": batch,
            "material_number": material_number,
            "qty": qty,
            "status_column_value": status_column_value,
            "slocation": slocation,
            "batch_storage_bin": batch_storage_bin,
            "bin": batch_storage_bin,
            "bin_family": get_bin_family(batch_storage_bin),
            "allowed_primary_bin": is_allowed_primary_bin(batch_storage_bin),
            "time_raw": time_raw,
            "entry_dt": entry_dt,
            "material_status": material_status,
            "category": category_from_material_status(material_status),
            "mvt": mvt,
            "is_dispatch": mvt in DISPATCH_MVTS,
            "is_added": mvt in ADDED_MVTS or not mvt,
            "fi_rel_text": get_value(row, "FI_Rel_text", "FI Rel Text"),
            "sbu_rel_text": get_value(row, "SBU_Rel_text", "SBU_RelStatus", "SBU Rel Text"),
            "customer": first_nonempty(
                get_value(row, "CustomerName", "Customer Name"),
                get_value(row, "Sold to party Name"),
                get_value(row, "Ship to party Name"),
                get_value(row, "Customer"),
                get_value(row, "Sold to party"),
                get_value(row, "Ship to party"),
            ),
            "customer_city": first_nonempty(get_value(row, "CustomerCity"), get_value(row, "Sold to party City"), get_value(row, "Ship to party City")),
            "dispatch_mode": get_value(row, "Disp Mode", "DispMode", "Dispatch Mode"),
            "payment_status": get_value(row, "Payment Status", "Payment_Status"),
            "bal_to_bill": safe_float(get_value(row, "Bal2Bill", "Bal To Bill", "Balance To Bill")),
            "grade": first_nonempty(get_value(row, "BATCH-V_INT_GRADE"), get_value(row, "V_INT_GRADE"), get_value(row, "BATCH-P_EXT_GRADE")),
            "quality": first_nonempty(get_value(row, "BATCH-V_QUALITY"), get_value(row, "V_QUALITY"), get_value(row, "QUALITY")),
            "quality_remark": first_nonempty(get_value(row, "BATCH-V_QUALITYREMARK"), get_value(row, "V_QUALITYREMARK"), get_value(row, "QUALITYREMARK")),
            "length": safe_float(get_value(row, "BATCH-V_LENGTH", "V_LENGTH")),
            "width": safe_float(get_value(row, "BATCH-V_WIDTH", "V_WIDTH")),
            "thickness": safe_float(get_value(row, "BATCH-V_THICKNESS", "V_THICKNESS")),
            "pieces": int(safe_float(get_value(row, "BATCH-V_PIECES", "V_PIECES", "Pieces")) or 1),
            "pdt_type": get_value(row, "BATCH-V_PDTYPE", "V_PDTYPE", "Object"),
            "aging_days_sheet": safe_float(get_value(row, "Aging Days", "Aging_Days", "Age Days")),
            "source_row_index": index + 1,
        }
        item["material_key"] = make_material_key(item)
        item["row_unique_key"] = f"{item['material_key']}|ROW:{index + 1}"
        item["identity_key"] = make_identity_key(item)

        if not item["identity_key"] and qty <= 0:
            return None
        return item

    def latest_current_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for item in items:
            identity = item.get("identity_key") or item.get("row_unique_key")
            old = latest.get(identity)
            if old is None:
                latest[identity] = item
                continue

            new_dt = item.get("entry_dt")
            old_dt = old.get("entry_dt")
            if isinstance(new_dt, datetime) and isinstance(old_dt, datetime):
                if new_dt >= old_dt:
                    latest[identity] = item
            elif isinstance(new_dt, datetime) and not isinstance(old_dt, datetime):
                latest[identity] = item
            elif not isinstance(new_dt, datetime) and not isinstance(old_dt, datetime):
                if int(item.get("source_row_index") or 0) >= int(old.get("source_row_index") or 0):
                    latest[identity] = item

        current = []
        for item in latest.values():
            if item.get("is_dispatch"):
                continue
            if item.get("qty", 0.0) <= 0:
                continue
            current.append(item)
        return current

    def load_db_snapshot_items() -> tuple[list[dict[str, Any]], str]:
        """Fast fallback from local tables that are already fed by Google Sheet sync.

        This avoids waiting for a live Google Sheet download on page load. The
        material_status_current table is maintained from the same sheet and is
        normally refreshed in the background by material_status_routes.py.
        """
        source = "database_snapshot_empty"
        db_rows: list[dict[str, Any]] = []

        with engine.begin() as con:
            if table_exists(con, "material_status_current"):
                db_rows = [dict(r) for r in con.execute(text("SELECT * FROM material_status_current")).mappings().all()]
                if db_rows:
                    source = "fast_database_snapshot_material_status_current"
            if not db_rows and table_exists(con, "plates"):
                db_rows = [dict(r) for r in con.execute(text("SELECT * FROM plates WHERE COALESCE(status,'') != 'Dispatched'")).mappings().all()]
                if db_rows:
                    source = "fast_database_snapshot_plates"

        items: list[dict[str, Any]] = []
        for idx, row in enumerate(db_rows):
            raw: dict[str, Any] = {}
            raw_value = row.get("raw_json")
            if isinstance(raw_value, dict):
                raw = raw_value
            elif raw_value:
                try:
                    raw = json.loads(raw_value)
                except Exception:
                    raw = {}

            pk_mat_batch = first_nonempty(row.get("pk_mat_batch"), raw.get("pk_mat_batch"), raw.get("PK_Mat_batch"), raw.get("PK Mat Batch"), row.get("plate_id"))
            so_item = first_nonempty(row.get("so_item"), raw.get("so_item"), raw.get("SO_ITEM"), raw.get("SO Item"))
            so_no = first_nonempty(row.get("so_no"), raw.get("so_no"), raw.get("SO No"), raw.get("SO_No"), raw.get("SO"))
            batch = first_nonempty(row.get("batch"), raw.get("batch"), raw.get("Batch"), row.get("plate_id"))
            material_number = first_nonempty(row.get("material_number"), raw.get("material_number"), raw.get("Material Number"), raw.get("Material"))
            qty = safe_float(first_nonempty(row.get("qty"), row.get("weight"), raw.get("qty"), raw.get("Qty"), raw.get("Weight")))
            slocation = first_nonempty(row.get("slocation"), raw.get("slocation"), raw.get("SLocation"))
            batch_storage_bin = first_nonempty(row.get("batch_storage_bin"), row.get("bin"), raw.get("batch_storage_bin"), raw.get("Batch Storage Bin"), raw.get("BinNo"))
            material_status = normalize_status(first_nonempty(row.get("material_status"), row.get("Material_Status"), raw.get("material_status"), raw.get("Material_Status"), raw.get("Material Status")))
            category = first_nonempty(row.get("category"), raw.get("category"), category_from_material_status(material_status))
            time_raw = first_nonempty(raw.get("time_raw"), raw.get("TimeOfEntry"), row.get("status_started_at"), row.get("first_seen_at"), row.get("created_at"), row.get("added_at"))
            entry_dt = parse_dt(time_raw)

            item = {
                "pk_mat_batch": pk_mat_batch,
                "so_item": so_item,
                "so_no": so_no,
                "batch": batch,
                "material_number": material_number,
                "qty": qty,
                "status_column_value": first_nonempty(row.get("status"), raw.get("status_column_value"), raw.get("Status")),
                "slocation": slocation,
                "batch_storage_bin": batch_storage_bin,
                "bin": batch_storage_bin,
                "bin_family": first_nonempty(row.get("bin_family"), get_bin_family(batch_storage_bin)),
                "allowed_primary_bin": is_allowed_primary_bin(batch_storage_bin),
                "time_raw": time_raw,
                "entry_dt": entry_dt,
                "material_status": material_status,
                "category": category_from_material_status(material_status) if category not in {"FG", "WIP", "BLANK"} else category,
                "mvt": first_nonempty(raw.get("mvt"), raw.get("MVT")),
                "is_dispatch": False,
                "is_added": False,
                "fi_rel_text": first_nonempty(raw.get("fi_rel_text"), raw.get("FI_Rel_text"), row.get("FI_Rel_text")),
                "sbu_rel_text": first_nonempty(raw.get("sbu_rel_text"), raw.get("SBU_RelStatus"), row.get("SBU_RelStatus")),
                "customer": first_nonempty(raw.get("customer"), raw.get("CustomerName"), raw.get("Customer"), row.get("customer")),
                "customer_city": first_nonempty(raw.get("customer_city"), raw.get("CustomerCity"), row.get("CustomerCity")),
                "dispatch_mode": first_nonempty(raw.get("dispatch_mode"), raw.get("DispMode"), row.get("dispatch_mode")),
                "payment_status": first_nonempty(raw.get("payment_status"), raw.get("Payment Status")),
                "bal_to_bill": safe_float(first_nonempty(raw.get("bal_to_bill"), raw.get("Bal2Bill"))),
                "grade": first_nonempty(raw.get("grade"), raw.get("BATCH-V_INT_GRADE"), raw.get("V_INT_GRADE"), row.get("grade")),
                "quality": first_nonempty(raw.get("quality"), raw.get("BATCH-V_QUALITY"), raw.get("V_QUALITY")),
                "quality_remark": first_nonempty(raw.get("quality_remark"), raw.get("BATCH-V_QUALITYREMARK"), raw.get("V_QUALITYREMARK")),
                "length": safe_float(first_nonempty(raw.get("length"), raw.get("BATCH-V_LENGTH"), row.get("length"))),
                "width": safe_float(first_nonempty(raw.get("width"), raw.get("BATCH-V_WIDTH"), row.get("width"))),
                "thickness": safe_float(first_nonempty(raw.get("thickness"), raw.get("BATCH-V_THICKNESS"), row.get("thickness"))),
                "pieces": int(safe_float(first_nonempty(raw.get("pieces"), raw.get("BATCH-V_PIECES"), row.get("pieces"))) or 1),
                "pdt_type": first_nonempty(raw.get("pdt_type"), raw.get("BATCH-V_PDTYPE"), raw.get("Object")),
                "aging_days_sheet": safe_float(first_nonempty(raw.get("aging_days_sheet"), raw.get("Aging Days"))),
                "source_row_index": int(row.get("source_row_index") or raw.get("source_row_index") or idx + 1),
            }
            item["material_key"] = first_nonempty(row.get("material_key"), raw.get("material_key"), make_material_key(item))
            item["row_unique_key"] = first_nonempty(raw.get("row_unique_key"), f"{item['material_key']}|ROW:{item['source_row_index']}")
            item["identity_key"] = make_identity_key(item)
            item["fi_cleared"] = is_fi_cleared(item.get("fi_rel_text"))

            # Planning page may use committed dispatch dates when present.
            committed_raw = first_nonempty(
                raw.get("committed_dispatch_raw"), raw.get("Committed Dispatch Date"),
                raw.get("Dispatch Date"), raw.get("Delivery Date"), raw.get("Required Delivery Date")
            )
            item["committed_dispatch_raw"] = committed_raw
            item["committed_dispatch_dt"] = parse_dt(committed_raw)

            if item.get("qty", 0.0) > 0 or item.get("identity_key"):
                items.append(item)

        return items, source

    def load_sheet_inventory() -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        raw_rows, source_error = fetch_google_sheet_rows()
        parsed_items: list[dict[str, Any]] = []
        used_db_snapshot = False
        db_snapshot_source = ""

        if raw_rows:
            for idx, row in enumerate(raw_rows):
                item = row_to_sheet_item(row, idx)
                if item is not None:
                    parsed_items.append(item)
        else:
            parsed_items, db_snapshot_source = load_db_snapshot_items()
            used_db_snapshot = True

        current_items = latest_current_items(parsed_items)
        missing_fields: set[str] = set()
        for item in current_items:
            if item.get("category") in {"FG", "WIP"}:
                if not item.get("so_no"):
                    missing_fields.add("SO No")
                if not item.get("so_item"):
                    missing_fields.add("SO_ITEM")

        source = "google_sheet_api_via_yard_google_sheets.fetch_sheet_rows"
        if used_db_snapshot:
            source = f"{db_snapshot_source} (fast page load while live Google Sheet refresh runs in background)"

        return current_items, parsed_items, {
            "source": source,
            "data_gap": bool(source_error or missing_fields),
            "missing_fields": sorted(missing_fields),
            "source_error": source_error,
            "raw_sheet_rows": len(raw_rows),
            "parsed_rows": len(parsed_items),
            "inventory_rows": len(current_items),
            "used_database_snapshot_for_speed": used_db_snapshot,
        }

    # ---------------------------------------------------------------------
    # Aging tracking: Google Sheet snapshot + SQLite status tracking
    # ---------------------------------------------------------------------
    def create_aging_tables(con) -> None:
        con.execute(text("""
            CREATE TABLE IF NOT EXISTS material_status_current (
                material_key TEXT PRIMARY KEY
            )
        """))
        con.execute(text("""
            CREATE TABLE IF NOT EXISTS material_status_transitions (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY
            )
        """))

        current_required_columns = {
            "pk_mat_batch": "TEXT",
            "so_item": "TEXT",
            "batch": "TEXT",
            "material_number": "TEXT",
            "qty": "REAL",
            "slocation": "TEXT",
            "batch_storage_bin": "TEXT",
            "bin_family": "TEXT",
            "material_status": "TEXT",
            "category": "TEXT",
            "status_started_at": "TEXT",
            "first_seen_at": "TEXT",
            "last_seen_at": "TEXT",
            "source_row_index": "INTEGER",
            "raw_json": "TEXT",
        }
        transitions_required_columns = {
            "material_key": "TEXT",
            "pk_mat_batch": "TEXT",
            "so_item": "TEXT",
            "batch": "TEXT",
            "material_number": "TEXT",
            "qty": "REAL",
            "slocation": "TEXT",
            "batch_storage_bin": "TEXT",
            "bin_family": "TEXT",
            "from_status": "TEXT",
            "to_status": "TEXT",
            "from_category": "TEXT",
            "to_category": "TEXT",
            "detected_at": "TEXT",
            "duration_seconds": "REAL DEFAULT 0",
            "raw_json": "TEXT",
        }
        add_missing_columns(con, "material_status_current", current_required_columns)
        add_missing_columns(con, "material_status_transitions", transitions_required_columns)
        con.execute(text("CREATE INDEX IF NOT EXISTS idx_material_status_current_category ON material_status_current (category)"))
        con.execute(text("CREATE INDEX IF NOT EXISTS idx_material_status_transitions_detected_at ON material_status_transitions (detected_at)"))

    def item_raw_json(item: dict[str, Any]) -> str:
        safe = dict(item)
        if isinstance(safe.get("entry_dt"), datetime):
            safe["entry_dt"] = safe["entry_dt"].isoformat()
        return json.dumps(safe, ensure_ascii=False, default=str)

    def save_snapshot_and_attach_aging(items: list[dict[str, Any]]) -> dict[str, Any]:
        now = datetime.now(IST_TZ)
        now_iso = iso_ist(now)
        inserted = updated = transitions_created = 0

        with engine.begin() as con:
            create_aging_tables(con)

            for item in items:
                # Track only meaningful live status rows. Blank rows are allowed but
                # do not affect FG/WIP aging KPIs until business logic is added.
                material_key = item.get("material_key") or item.get("row_unique_key")
                if not material_key:
                    continue

                existing = con.execute(
                    text("""
                        SELECT material_key, material_status, category,
                               status_started_at, first_seen_at, last_seen_at
                        FROM material_status_current
                        WHERE material_key = :material_key
                    """),
                    {"material_key": material_key},
                ).mappings().fetchone()

                entry_dt = item.get("entry_dt")
                first_seen_default = entry_dt.isoformat() if isinstance(entry_dt, datetime) else now_iso

                if not existing:
                    con.execute(
                        text("""
                            INSERT INTO material_status_current (
                                material_key, pk_mat_batch, so_item, batch, material_number,
                                qty, slocation, batch_storage_bin, bin_family,
                                material_status, category, status_started_at, first_seen_at,
                                last_seen_at, source_row_index, raw_json
                            ) VALUES (
                                :material_key, :pk_mat_batch, :so_item, :batch, :material_number,
                                :qty, :slocation, :batch_storage_bin, :bin_family,
                                :material_status, :category, :status_started_at, :first_seen_at,
                                :last_seen_at, :source_row_index, :raw_json
                            )
                        """),
                        {
                            "material_key": material_key,
                            "pk_mat_batch": item.get("pk_mat_batch"),
                            "so_item": item.get("so_item"),
                            "batch": item.get("batch"),
                            "material_number": item.get("material_number"),
                            "qty": item.get("qty"),
                            "slocation": item.get("slocation"),
                            "batch_storage_bin": item.get("batch_storage_bin"),
                            "bin_family": item.get("bin_family"),
                            "material_status": item.get("material_status"),
                            "category": item.get("category"),
                            "status_started_at": first_seen_default,
                            "first_seen_at": first_seen_default,
                            "last_seen_at": now_iso,
                            "source_row_index": item.get("source_row_index"),
                            "raw_json": item_raw_json(item),
                        },
                    )
                    inserted += 1
                    continue

                old_status = existing["material_status"] or ""
                old_category = existing["category"] or ""
                new_status = item.get("material_status") or ""
                new_category = item.get("category") or ""
                old_status_started_at = existing["status_started_at"] or first_seen_default
                old_first_seen_at = existing["first_seen_at"] or first_seen_default
                status_changed = old_status != new_status or old_category != new_category

                duration_seconds = 0.0
                if status_changed:
                    try:
                        old_started = parse_dt(old_status_started_at) or now
                        duration_seconds = max(0.0, (now - old_started.astimezone(IST_TZ)).total_seconds())
                    except Exception:
                        duration_seconds = 0.0

                    con.execute(
                        text("""
                            INSERT INTO material_status_transitions (
                                material_key, pk_mat_batch, so_item, batch, material_number,
                                qty, slocation, batch_storage_bin, bin_family,
                                from_status, to_status, from_category, to_category,
                                detected_at, duration_seconds, raw_json
                            ) VALUES (
                                :material_key, :pk_mat_batch, :so_item, :batch, :material_number,
                                :qty, :slocation, :batch_storage_bin, :bin_family,
                                :from_status, :to_status, :from_category, :to_category,
                                :detected_at, :duration_seconds, :raw_json
                            )
                        """),
                        {
                            "material_key": material_key,
                            "pk_mat_batch": item.get("pk_mat_batch"),
                            "so_item": item.get("so_item"),
                            "batch": item.get("batch"),
                            "material_number": item.get("material_number"),
                            "qty": item.get("qty"),
                            "slocation": item.get("slocation"),
                            "batch_storage_bin": item.get("batch_storage_bin"),
                            "bin_family": item.get("bin_family"),
                            "from_status": old_status,
                            "to_status": new_status,
                            "from_category": old_category,
                            "to_category": new_category,
                            "detected_at": now_iso,
                            "duration_seconds": duration_seconds,
                            "raw_json": item_raw_json(item),
                        },
                    )
                    transitions_created += 1

                con.execute(
                    text("""
                        UPDATE material_status_current
                        SET pk_mat_batch = :pk_mat_batch,
                            so_item = :so_item,
                            batch = :batch,
                            material_number = :material_number,
                            qty = :qty,
                            slocation = :slocation,
                            batch_storage_bin = :batch_storage_bin,
                            bin_family = :bin_family,
                            material_status = :material_status,
                            category = :category,
                            status_started_at = :status_started_at,
                            first_seen_at = :first_seen_at,
                            last_seen_at = :last_seen_at,
                            source_row_index = :source_row_index,
                            raw_json = :raw_json
                        WHERE material_key = :material_key
                    """),
                    {
                        "material_key": material_key,
                        "pk_mat_batch": item.get("pk_mat_batch"),
                        "so_item": item.get("so_item"),
                        "batch": item.get("batch"),
                        "material_number": item.get("material_number"),
                        "qty": item.get("qty"),
                        "slocation": item.get("slocation"),
                        "batch_storage_bin": item.get("batch_storage_bin"),
                        "bin_family": item.get("bin_family"),
                        "material_status": new_status,
                        "category": new_category,
                        "status_started_at": now_iso if status_changed else old_status_started_at,
                        "first_seen_at": old_first_seen_at,
                        "last_seen_at": now_iso,
                        "source_row_index": item.get("source_row_index"),
                        "raw_json": item_raw_json(item),
                    },
                )
                updated += 1

            rows = con.execute(
                text("""
                    SELECT material_key, status_started_at, first_seen_at, category
                    FROM material_status_current
                """)
            ).mappings().fetchall()

        status_started_by_key = {row["material_key"]: row["status_started_at"] for row in rows}
        first_seen_by_key = {row["material_key"]: row["first_seen_at"] for row in rows}

        for item in items:
            start_raw = status_started_by_key.get(item.get("material_key")) or first_seen_by_key.get(item.get("material_key"))
            start_dt = parse_dt(start_raw) if start_raw else None
            if not start_dt and isinstance(item.get("entry_dt"), datetime):
                start_dt = item["entry_dt"]
            if start_dt:
                item["age_days"] = max(0.0, (now - start_dt.astimezone(IST_TZ)).total_seconds() / 86400.0)
            elif item.get("aging_days_sheet"):
                item["age_days"] = safe_float(item.get("aging_days_sheet"))
            else:
                item["age_days"] = 0.0

        return {
            "aging_source": "Google Sheet current rows + SQLite material_status_current/status_started_at",
            "snapshot_inserted": inserted,
            "snapshot_updated": updated,
            "transitions_created_this_call": transitions_created,
        }

    def attach_aging_from_db(items: list[dict[str, Any]]) -> dict[str, Any]:
        """Attach age quickly by reading SQLite tracking once, without slow writes."""
        now = datetime.now(IST_TZ)
        status_started_by_key: dict[str, Any] = {}
        first_seen_by_key: dict[str, Any] = {}

        try:
            with engine.begin() as con:
                if table_exists(con, "material_status_current"):
                    rows = con.execute(
                        text("""
                            SELECT material_key, status_started_at, first_seen_at
                            FROM material_status_current
                        """)
                    ).mappings().all()
                    status_started_by_key = {row["material_key"]: row["status_started_at"] for row in rows}
                    first_seen_by_key = {row["material_key"]: row["first_seen_at"] for row in rows}
        except Exception:
            status_started_by_key = {}
            first_seen_by_key = {}

        for item in items:
            key = item.get("material_key")
            start_raw = status_started_by_key.get(key) or first_seen_by_key.get(key)
            start_dt = parse_dt(start_raw) if start_raw else None
            if not start_dt and isinstance(item.get("entry_dt"), datetime):
                start_dt = item["entry_dt"]
            if start_dt:
                item["age_days"] = max(0.0, (now - start_dt.astimezone(IST_TZ)).total_seconds() / 86400.0)
            elif item.get("aging_days_sheet"):
                item["age_days"] = safe_float(item.get("aging_days_sheet"))
            else:
                item["age_days"] = 0.0

        return {
            "aging_source": "Fast SQLite read from material_status_current/status_started_at plus Google Sheet rows",
            "aging_write_mode": "background/material_status_page tracking only; no slow per-page DB writes",
        }

    # ---------------------------------------------------------------------
    # Calculations
    # ---------------------------------------------------------------------
    def is_fg(item: dict[str, Any]) -> bool:
        return item.get("category") == "FG"

    def is_wip(item: dict[str, Any]) -> bool:
        return item.get("category") == "WIP"

    def risk_for_age(days: float, target: int) -> str:
        if days <= target * 0.8:
            return "green"
        if days <= target:
            return "yellow"
        if days <= target * 1.5:
            return "orange"
        if days <= target * 2.5:
            return "red"
        return "purple"

    def aging_stats(rows: list[dict[str, Any]], want_fg: bool) -> dict[str, Any]:
        filtered = [r for r in rows if is_fg(r) == want_fg and (is_fg(r) or is_wip(r))]
        target = FG_TARGET_DAYS if want_fg else WIP_TARGET_DAYS
        ages = [safe_float(r.get("age_days")) for r in filtered]
        over = [a for a in ages if a > target]
        weight = sum(safe_float(r.get("qty")) for r in filtered)
        return {
            "count": len(filtered),
            "weight": round(weight, 2),
            "average_age_days": round(sum(ages) / len(ages), 2) if ages else 0.0,
            "maximum_age_days": round(max(ages), 2) if ages else 0.0,
            "over_target_count": len(over),
            "target_days": target,
            "risk": risk_for_age(max(ages) if ages else 0.0, target),
        }

    def heatmap(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            if not (is_fg(row) or is_wip(row)):
                continue
            bin_code = normalize_text(row.get("batch_storage_bin")) or "UNKNOWN"
            grouped[bin_code].append(row)

        out = []
        for bin_code, items in grouped.items():
            ages = [safe_float(i.get("age_days")) for i in items]
            max_age = max(ages) if ages else 0.0
            avg_age = sum(ages) / len(ages) if ages else 0.0
            has_fg = any(is_fg(i) for i in items)
            target = FG_TARGET_DAYS if has_fg else WIP_TARGET_DAYS
            out.append({
                "bin": bin_code,
                "max_age_days": round(max_age, 2),
                "avg_age_days": round(avg_age, 2),
                "risk": risk_for_age(max_age, target),
                "items": len(items),
                "weight": round(sum(safe_float(i.get("qty")) for i in items), 2),
            })

        risk_rank = {"purple": 0, "red": 1, "orange": 2, "yellow": 3, "green": 4}
        out.sort(key=lambda x: (risk_rank.get(x["risk"], 9), -x["max_age_days"], x["bin"]))
        return out

    def vehicle_tat() -> dict[str, Any]:
        # The attached Google Sheet does not contain vehicle gate-in/gate-out fields.
        # So this remains a transparent data gap rather than a fake calculation.
        return {
            "vehicle_waiting": 0,
            "vehicle_loading": 0,
            "vehicle_finished": 0,
            "average_tat_minutes": 0.0,
            "maximum_tat_minutes": 0.0,
            "target_minutes": VEHICLE_TAT_TARGET_MINUTES,
            "data_gap": True,
            "source": "google_sheet_missing_vehicle_gate_in_gate_out_columns",
            "timeline": [],
        }

    def ftr_dashboard(rows: list[dict[str, Any]]) -> dict[str, Any]:
        production_rows = [r for r in rows if is_fg(r) or is_wip(r)]
        total = len(production_rows)
        rejected = 0
        rework = 0
        root_causes: dict[str, int] = defaultdict(int)
        grade_map: dict[str, int] = defaultdict(int)
        thickness_map: dict[str, int] = defaultdict(int)

        for row in production_rows:
            text_blob = " ".join([
                normalize_text(row.get("status_column_value")).lower(),
                normalize_text(row.get("material_status")).lower(),
                normalize_text(row.get("quality")).lower(),
                normalize_text(row.get("quality_remark")).lower(),
            ])
            is_bad = any(token in text_blob for token in QUALITY_BAD_TOKENS)
            if any(token in text_blob for token in ["reject", "rejected", "defect", "defective", "scrap"]):
                rejected += 1
            elif is_bad:
                rework += 1

            if is_bad:
                cause = normalize_text(row.get("quality_remark")) or normalize_text(row.get("quality")) or "Quality / Rework"
                root_causes[cause[:60]] += 1
                grade_map[normalize_text(row.get("grade")) or "Unknown"] += 1
                thickness_map[str(row.get("thickness") or "Unknown")] += 1

        bad = rejected + rework
        ftr = round(((total - bad) / total) * 100.0, 1) if total else 100.0
        return {
            "ftr_percent": ftr,
            "rejected": rejected,
            "rework": rework,
            "repeat_processing": bad,
            "root_causes": [{"label": k, "value": v} for k, v in sorted(root_causes.items(), key=lambda x: -x[1])[:10]],
            "grade_wise": [{"label": k, "value": v} for k, v in sorted(grade_map.items(), key=lambda x: -x[1])[:12]],
            "thickness_wise": [{"label": k, "value": v} for k, v in sorted(thickness_map.items(), key=lambda x: -x[1])[:12]],
            "mill_wise": [],
            "data_gap": False if total else True,
        }

    def events_today_summary(all_sheet_rows: list[dict[str, Any]]) -> dict[str, Any]:
        now = datetime.now(IST_TZ)
        today = now.date()
        added_today = 0.0
        dispatch_today = 0.0
        added_count = 0
        dispatch_count = 0

        for row in all_sheet_rows:
            entry_dt = row.get("entry_dt")
            if not isinstance(entry_dt, datetime):
                continue
            if entry_dt.astimezone(IST_TZ).date() != today:
                continue

            mvt = clean_code(row.get("mvt"))
            qty = safe_float(row.get("qty"))
            if mvt in DISPATCH_MVTS:
                dispatch_today += qty
                dispatch_count += 1
            elif mvt in ADDED_MVTS or not mvt:
                added_today += qty
                added_count += 1

        dispatch_conversion = round((dispatch_today / added_today) * 100.0, 1) if added_today else 0.0
        capacity_util = round(min((dispatch_today / DEFAULT_DISPATCH_CAPACITY_TONS) * 100.0, 100.0), 1)
        return {
            "added_today": round(added_today, 2),
            "dispatch_today": round(dispatch_today, 2),
            "rolling_vs_finishing": 0.0,
            "finishing_vs_dispatch": 0.0,
            "dispatch_conversion_percent": dispatch_conversion,
            "capacity_utilization_percent": capacity_util,
            "added_event_count": added_count,
            "dispatch_event_count": dispatch_count,
            "data_gap": False,
            "source": "google_sheet_mvt_101_601_641_timeofentry",
        }

    def build_response() -> dict[str, Any]:
        rows, all_sheet_rows, debug = load_sheet_inventory()
        aging_debug = attach_aging_from_db(rows)
        debug.update(aging_debug)

        wip = aging_stats(rows, False)
        fg = aging_stats(rows, True)
        heat = heatmap(rows)
        tat = vehicle_tat()
        ftr = ftr_dashboard(rows)
        efficiency = events_today_summary(all_sheet_rows)

        critical_orders = len([
            r for r in rows
            if (is_wip(r) and safe_float(r.get("age_days")) > WIP_TARGET_DAYS)
            or (is_fg(r) and safe_float(r.get("age_days")) > FG_TARGET_DAYS)
        ])
        live_rows_count = len([r for r in rows if is_fg(r) or is_wip(r)])

        response = {
            "wip_aging": wip,
            "fg_aging": fg,
            "aging_heatmap": heat,
            "vehicle_tat": tat,
            "ftr_dashboard": ftr,
            "planning_efficiency": efficiency,
            "executive_summary": {
                "todays_dispatch": efficiency.get("dispatch_today", 0.0),
                "todays_otif": max(round(100.0 - ((critical_orders / max(live_rows_count, 1)) * 100.0), 1), 0.0),
                "todays_wip": wip.get("count", 0),
                "todays_fg": fg.get("count", 0),
                "todays_delays": wip.get("over_target_count", 0) + fg.get("over_target_count", 0),
                "todays_critical_orders": critical_orders,
            },
            "debug": debug,
        }
        if tat.get("data_gap"):
            response["debug"]["data_gap"] = True
            response["debug"].setdefault("missing_fields", []).append("vehicle gate-in/gate-out data not present in Google Sheet")
        return response

    def cached_build_response() -> dict[str, Any]:
        # The expensive response is a deterministic derivative of the committed
        # Yard Google snapshot. Do not make the first browser after an arbitrary
        # 60-second TTL pay for build_response(); rebuild only when source_version changes.
        key = yard_google_sheets.get_source_version()
        with response_cache_lock:
            cached = response_cache.get("data")
            if cached is not None and response_cache.get("key") == key:
                data = dict(cached)
                debug = dict(data.get("debug") or {})
                debug["cache_status"] = "served_from_source_version_cache"
                debug["source_version"] = key
                data["debug"] = debug
                return data

            # Single-flight: one request builds a new source version while other
            # callers queue behind this lock instead of running duplicate builds.
            data = build_response()
            data.setdefault("debug", {})["cache_status"] = "fresh_calculation"
            data["debug"]["source_version"] = key
            response_cache["data"] = data
            response_cache["key"] = key
            return dict(data)

    @app.get("/performance-aging", endpoint="performance_aging_page")
    def performance_aging_page():
        return render_template("performance_aging.html")

    @app.get("/api/performance_aging_data", endpoint="api_performance_aging_data")
    def api_performance_aging_data():
        try:
            return jsonify(cached_build_response())
        except Exception as exc:
            return jsonify({
                "wip_aging": {},
                "fg_aging": {},
                "aging_heatmap": [],
                "vehicle_tat": {},
                "ftr_dashboard": {},
                "planning_efficiency": {},
                "executive_summary": {},
                "debug": {
                    "source": "google_sheet_api_via_yard_google_sheets.fetch_sheet_rows + SQLite aging tracking",
                    "data_gap": True,
                    "missing_fields": [],
                    "error": str(exc),
                },
            }), 200

    @app.get("/api/performance_aging_heatmap", endpoint="api_performance_aging_heatmap")
    def api_performance_aging_heatmap():
        try:
            data = cached_build_response()
            return jsonify({"heatmap": data.get("aging_heatmap", []), "debug": data.get("debug", {})})
        except Exception as exc:
            return jsonify({"heatmap": [], "debug": {"data_gap": True, "error": str(exc)}}), 200

    return True
