from __future__ import annotations

import csv
import io
import json
import re
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Any

from flask import jsonify, render_template
from sqlalchemy import text

import yard_google_sheets
from material_business_rules import (
    classify_material_status as _shared_classify_material_status,
    detect_special_category as _shared_special_category,
    special_label as _shared_special_label,
)


# Kept only for display/debug payloads that report which source URL is in
# use. Actual fetching goes through the shared yard_google_sheets cache —
# this file no longer downloads the primary sheet independently.
GOOGLE_SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl"
    "/pub?output=csv"
)

IST_TZ = timezone(timedelta(hours=5, minutes=30))
CSV_CACHE_SECONDS = 60

# Primary FG/WIP stock should only come from these Batch Storage Bin families.
ALLOWED_BIN_PREFIXES = {"EF", "AC", "CD", "DE", "CTL", "BWP"}

# Strict FG rule:
# Only "Finished Status" is FG.
# Any other non-blank Material_Status is WIP.
# Blank Material_Status rows are intentionally NOT classified as FG or WIP.
# Blank business logic will be added later.

_csv_cache: dict[str, Any] = {
    "fetched_at": 0.0,
    "rows": [],
    "error": None,
}

# ---------------------------------------------------------------------------
# PERFORMANCE FIX: separate "synchronize + build" from "serve".
#
# GET /api/material_status_data used to call _save_snapshot_and_record_
# transitions() (a per-row SQLite SELECT/UPDATE/INSERT loop over the full
# Google snapshot) directly, on every single browser request. Under load
# this is exactly what was saturating Waitress worker threads.
#
# Now:
#   - _build_material_status_payload() does the expensive work (parse rows,
#     sync material_status_current/transitions, compute the whole JSON
#     payload); _do_sync_and_publish() publishes the finished dict into
#     _prepared, atomically, tagged with the Google source_version it was
#     built from.
#   - It is guarded by _material_status_sync_lock (single sync at a time)
#     and a last-processed-source-version check, so the same 7,000-row
#     snapshot is never persisted twice.
#   - The GET route is now a pure read: it (a) opportunistically asks for a
#     sync in a NON-BLOCKING way (so if nobody else is syncing right now it
#     kicks one off in the background) and (b) immediately returns whatever
#     the last successfully prepared payload is. It never waits on the
#     lock and never performs the SQLite write loop itself.
# ---------------------------------------------------------------------------
_material_status_sync_lock = threading.Lock()
_prepared: dict[str, Any] = {
    "payload": None,            # last successfully built JSON-able dict
    "source_version": None,     # yard_google_sheets source_version it reflects
    "built_at": 0.0,
    "build_error": None,
}


def register_material_status_routes(app, helpers):
    engine = helpers["engine"]

    def _now_ist() -> datetime:
        return datetime.now(IST_TZ)

    def _iso_ist(dt: datetime | None = None) -> str:
        if dt is None:
            dt = _now_ist()
        return dt.astimezone(IST_TZ).replace(microsecond=0).isoformat()

    def _normalize_text(value: Any) -> str:
        if value is None:
            return ""
        return " ".join(str(value).strip().split())

    def _normalize_key(value: Any) -> str:
        if value is None:
            return ""
        return re.sub(r"[^a-z0-9]+", "", str(value).strip().lower())

    def _clean_code(value: Any) -> str:
        return _normalize_text(value).upper()

    def _normalize_status(value: Any) -> str:
        return _normalize_text(value)

    def _parse_float(value: Any) -> float:
        if value is None:
            return 0.0

        s = str(value).strip()
        if not s:
            return 0.0

        s = s.replace(",", "")
        s = s.replace("MT", "").replace("mt", "")
        s = s.replace("TON", "").replace("Ton", "").replace("ton", "")
        s = s.strip()

        match = re.search(r"-?\d+(?:\.\d+)?", s)
        if not match:
            return 0.0

        try:
            return float(match.group(0))
        except Exception:
            return 0.0

    def _parse_datetime(value: Any) -> datetime | None:
        if value is None:
            return None

        raw = str(value).strip()
        if not raw:
            return None

        try:
            serial = float(raw)
            if 20000 <= serial <= 80000:
                base = datetime(1899, 12, 30, tzinfo=IST_TZ)
                return base + timedelta(days=serial)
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
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%d-%m-%Y %H:%M:%S",
            "%d-%m-%Y %H:%M",
            "%d-%m-%Y",
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y %H:%M",
            "%d/%m/%Y",
            "%m/%d/%Y %H:%M:%S",
            "%m/%d/%Y %H:%M",
            "%m/%d/%Y",
            "%d-%b-%Y %H:%M:%S",
            "%d-%b-%Y %H:%M",
            "%d-%b-%Y",
            "%d %b %Y %H:%M:%S",
            "%d %b %Y %H:%M",
            "%d %b %Y",
        ]

        for fmt in formats:
            try:
                dt = datetime.strptime(raw, fmt)
                return dt.replace(tzinfo=IST_TZ)
            except Exception:
                continue

        return None

    def _format_duration(seconds: float | int | None) -> str:
        if seconds is None:
            return "--"

        try:
            seconds = float(seconds)
        except Exception:
            return "--"

        if seconds <= 0:
            return "Just now"

        minutes, _seconds = divmod(int(seconds), 60)
        hours, minutes = divmod(minutes, 60)
        days, hours = divmod(hours, 24)

        parts = []

        if days > 0:
            parts.append(f"{days} day{'s' if days != 1 else ''}")

        if hours > 0:
            parts.append(f"{hours} hour{'s' if hours != 1 else ''}")

        if minutes > 0 and days == 0:
            parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")

        return " ".join(parts) if parts else "Just now"

    def _get_value(row: dict[str, Any], *names: str) -> str:
        for name in names:
            key = _normalize_key(name)
            if key in row:
                value = row.get(key)
                if value is not None:
                    return str(value).strip()
        return ""

    def _get_bin_family(batch_storage_bin: str) -> str:
        raw = _clean_code(batch_storage_bin)
        if not raw:
            return ""

        for prefix in sorted(ALLOWED_BIN_PREFIXES, key=len, reverse=True):
            if raw.startswith(prefix):
                return prefix

        return ""

    def _is_allowed_primary_bin(batch_storage_bin: str) -> bool:
        return _get_bin_family(batch_storage_bin) in ALLOWED_BIN_PREFIXES

    def _is_ayrd(slocation: str) -> bool:
        return _clean_code(slocation) == "AYRD"

    def _category_from_material_status(material_status: str) -> str:
        # Shared authoritative rule: blank -> BLANK, Finished Status -> FG,
        # every other non-blank Material_Status -> WIP.
        return _shared_classify_material_status(material_status)

    def _special_category(pk_mat_batch: str, material_number: str) -> str:
        # Shared with Vehicle Sequencing so defective/mix/end-cut detection
        # cannot drift between the two modules.
        return _shared_special_category(pk_mat_batch, material_number)

    def _special_label(special_category: str) -> str:
        return _shared_special_label(special_category)

    def _is_ctl_coil(item: dict[str, Any]) -> bool:
        # CTL Coil rule set:
        # 1) PK_Mat_batch must start with CO_
        # 2) Exclude PK_Mat_batch starting with CO_MAPIPE
        # 3) Exclude defective material (reuse existing special_category detection)
        # 4) Batch must NOT be WAB
        # 5) Only SLocation == DECT
        pk = _clean_code(item.get("pk_mat_batch"))

        if not pk.startswith("CO_"):
            return False

        if pk.startswith("CO_MAPIPE"):
            return False

        if item.get("special_category"):
            return False

        if _clean_code(item.get("batch")) == "WAB":
            return False

        if _clean_code(item.get("slocation")) != "DECT":
            return False

        return True

    def _is_hr_slitter_coil(item: dict[str, Any]) -> bool:
        # HR Slitter Coils rule set:
        # 1) PK_Mat_batch must start with CO_
        # 2) Batch must NOT be WAB
        # 3) Only SLocation == STCL
        pk = _clean_code(item.get("pk_mat_batch"))

        if not pk.startswith("CO_"):
            return False

        if _clean_code(item.get("batch")) == "WAB":
            return False

        if _clean_code(item.get("slocation")) != "STCL":
            return False

        return True

    def _is_hr_slitted_coil(item: dict[str, Any]) -> bool:
        # HR Slitted Coils rule set:
        # 1) PK_Mat_batch must start with CS_
        # 2) Batch must NOT be WAB
        # 3) Only SLocation == STCL
        # 4) SO No must be populated (not blank)
        # 5) Exclude rows where Qty < 5 Tons
        pk = _clean_code(item.get("pk_mat_batch"))

        if not pk.startswith("CS_"):
            return False

        if _clean_code(item.get("batch")) == "WAB":
            return False

        if _clean_code(item.get("slocation")) != "STCL":
            return False

        if not _clean_code(item.get("so_no")):
            return False

        try:
            qty_val = float(item.get("qty") or 0.0)
        except Exception:
            qty_val = 0.0

        if qty_val < 5:
            return False

        return True

    def _is_psfs_coil(item: dict[str, Any]) -> bool:
        # PSFS for Coils rule set:
        # 1) PK_Mat_batch must start with CO_
        # 2) Batch must NOT be WAB
        # 3) SO No must be blank (ONLY blank SO No rows are included)
        # 4) Batch Storage Bin must NOT be WAB
        pk = _clean_code(item.get("pk_mat_batch"))

        if not pk.startswith("CO_"):
            return False

        if _clean_code(item.get("batch")) == "WAB":
            return False

        if _clean_code(item.get("so_no")):
            return False

        if _clean_code(item.get("batch_storage_bin")) == "WAB":
            return False

        return True

    def _make_material_key(item: dict[str, Any]) -> str:
        key_parts = [
            item.get("pk_mat_batch", ""),
            item.get("so_item", ""),
            item.get("batch", ""),
            item.get("material_number", ""),
            item.get("slocation", ""),
            item.get("batch_storage_bin", ""),
        ]
        return "|".join(_clean_code(x) for x in key_parts)

    def _make_row_unique_key(item: dict[str, Any]) -> str:
        base = _make_material_key(item)

        # Secondary rows can have repeated blank Batch/SO values.
        # For stock totals, each CSV row must remain countable.
        return f"{base}|ROW:{item.get('source_row_index')}"

    def _normalize_raw_sheet_rows(raw_rows) -> list[dict[str, Any]]:
        normalized_rows: list[dict[str, Any]] = []
        for raw_row in raw_rows:
            if not raw_row:
                continue

            normalized_row: dict[str, Any] = {}
            for col, value in raw_row.items():
                normalized_row[_normalize_key(col)] = _normalize_text(value)

            if any(str(v).strip() for v in normalized_row.values()):
                normalized_rows.append(normalized_row)
        return normalized_rows

    def _fetch_csv_rows(max_age_seconds: float | None = None) -> list[dict[str, Any]]:
        # Local short-lived cache of the NORMALIZED rows this module needs.
        # The raw CSV rows themselves come from the shared yard_google_sheets
        # cache, so this no longer triggers an independent Google download.
        now = time.time()

        if (
            max_age_seconds is None
            and _csv_cache["rows"]
            and now - float(_csv_cache["fetched_at"] or 0) < CSV_CACHE_SECONDS
        ):
            return _csv_cache["rows"]

        try:
            raw_rows = yard_google_sheets.fetch_sheet_rows(max_age_seconds=max_age_seconds)
            normalized_rows = _normalize_raw_sheet_rows(raw_rows)

            _csv_cache["rows"] = normalized_rows
            _csv_cache["fetched_at"] = now
            _csv_cache["error"] = None

            return normalized_rows

        except Exception as exc:
            _csv_cache["error"] = str(exc)

            if _csv_cache["rows"]:
                return _csv_cache["rows"]

            raise

    def _row_to_item(row: dict[str, Any], index: int) -> dict[str, Any] | None:
        pk_mat_batch = _get_value(
            row,
            "PK_Mat_batch",
            "PK Mat Batch",
            "PK_MAT_BATCH",
            "pkmatbatch",
        )

        so_item = _get_value(
            row,
            "SO_ITEM",
            "SO Item",
            "SOITEM",
        )

        so_no = _get_value(
            row,
            "SO No",
            "SO_No",
            "SONo",
            "SO_NO",
            "SO Number",
        )

        batch = _get_value(
            row,
            "Batch",
            "Batch No",
            "Batch_No",
            "BATCH",
        )

        material_number = _get_value(
            row,
            "Material Number",
            "Material_Number",
            "MATERIAL_NUMBER",
            "Material No",
        )

        qty = _parse_float(
            _get_value(
                row,
                "Qty",
                "Qty(Wt)",
                "Qty Wt",
                "Quantity",
                "Weight",
                "V_WEIGHT",
            )
        )

        status_column_value = _get_value(row, "Status")

        slocation = _get_value(
            row,
            "SLocation",
            "S Location",
            "Storage Location",
            "SLOCATION",
        )

        batch_storage_bin = _get_value(
            row,
            "Batch Storage Bin",
            "Batch_Storage_Bin",
            "Storage Bin",
            "Bin",
            "BIN",
        )

        time_raw = _get_value(
            row,
            "TimeOfEntry",
            "Time Of Entry",
            "Entry Time",
            "Timestamp",
            "Created At",
            "Last Updated",
            "Updated At",
        )

        # Do NOT use Status column for FG/WIP.
        # Only Material_Status is used.
        material_status = _normalize_status(
            _get_value(
                row,
                "Material_Status",
                "Material Status",
                "MATERIAL_STATUS",
            )
        )

        special_category = _special_category(pk_mat_batch, material_number)
        allowed_primary_bin = _is_allowed_primary_bin(batch_storage_bin)
        is_ayrd = _is_ayrd(slocation)

        # CTL Coil rows must be kept even when their Batch Storage Bin is a
        # non-standard/numeric bin (e.g. "2995788") that does not start with
        # one of the ALLOWED_BIN_PREFIXES. The CTL Coil rules never require a
        # specific bin family, only PK_Mat_batch/Batch/SLocation conditions,
        # so this must be checked before the early-return filter below or
        # valid CTL Coil rows get silently dropped.
        is_ctl_coil_precheck = _is_ctl_coil({
            "pk_mat_batch": pk_mat_batch,
            "batch": batch,
            "slocation": slocation,
            "special_category": special_category,
        })

        # HR Slitter Coils, HR Slitted Coils and PSFS for Coils rows must also
        # be kept even when their Batch Storage Bin is not in
        # ALLOWED_BIN_PREFIXES, since none of these rule sets require a
        # specific bin family. This must be checked before the early-return
        # filter below or valid rows get silently dropped.
        is_hr_slitter_coil_precheck = _is_hr_slitter_coil({
            "pk_mat_batch": pk_mat_batch,
            "batch": batch,
            "slocation": slocation,
        })

        is_hr_slitted_coil_precheck = _is_hr_slitted_coil({
            "pk_mat_batch": pk_mat_batch,
            "batch": batch,
            "slocation": slocation,
            "so_no": so_no,
            "qty": qty,
        })

        is_psfs_coil_precheck = _is_psfs_coil({
            "pk_mat_batch": pk_mat_batch,
            "batch": batch,
            "so_no": so_no,
            "batch_storage_bin": batch_storage_bin,
        })

        # Primary FG/WIP rows must be in allowed bins.
        # Secondary rows are kept even when their Batch Storage Bin is MIXPLATE, WAB, etc.
        # Auction Yard rows are also kept separately for display.
        if (
            not allowed_primary_bin
            and not special_category
            and not is_ayrd
            and not is_ctl_coil_precheck
            and not is_hr_slitter_coil_precheck
            and not is_hr_slitted_coil_precheck
            and not is_psfs_coil_precheck
        ):
            return None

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
            "bin_family": _get_bin_family(batch_storage_bin),
            "allowed_primary_bin": allowed_primary_bin,
            "time_raw": time_raw,
            "entry_dt": _parse_datetime(time_raw),
            "material_status": material_status,
            "source_row_index": index + 1,
            "is_ayrd": is_ayrd,
            "special_category": special_category,
        }

        item["category"] = _category_from_material_status(material_status)
        item["is_ctl_coil"] = _is_ctl_coil(item)
        item["is_hr_slitter_coil"] = _is_hr_slitter_coil(item)
        item["is_hr_slitted_coil"] = _is_hr_slitted_coil(item)
        item["is_psfs_coil"] = _is_psfs_coil(item)
        item["material_key"] = _make_material_key(item)

        if not item["material_key"].strip("|"):
            item["material_key"] = f"ROW-{index + 1}"

        item["row_unique_key"] = _make_row_unique_key(item)

        return item

    def _latest_items_by_key(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}

        for item in items:
            # For transition tracking, special rows do not matter for WIP->FG conversion.
            # Keep regular rows stable by material key.
            key = item["material_key"]
            old = latest.get(key)

            if old is None:
                latest[key] = item
                continue

            new_dt = item.get("entry_dt")
            old_dt = old.get("entry_dt")

            if new_dt and old_dt:
                if new_dt >= old_dt:
                    latest[key] = item
            elif new_dt and not old_dt:
                latest[key] = item
            elif not new_dt and not old_dt:
                if int(item.get("source_row_index") or 0) >= int(old.get("source_row_index") or 0):
                    latest[key] = item

        return list(latest.values())

    def _table_exists(con, table_name: str) -> bool:
        row = con.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() AND table_type='BASE TABLE' AND table_name=:table_name"),
            {"table_name": table_name},
        ).fetchone()
        return row is not None

    def _table_columns(con, table_name: str) -> set[str]:
        if not _table_exists(con, table_name):
            return set()

        rows = con.execute(text("SELECT ordinal_position-1, column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=:table_name ORDER BY ordinal_position"), {"table_name": table_name}).fetchall()
        return {row[1] for row in rows}

    def _add_missing_columns(con, table_name: str, required_columns: dict[str, str]) -> None:
        existing_columns = _table_columns(con, table_name)

        for column_name, column_type in required_columns.items():
            if column_name not in existing_columns:
                con.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))

    def _create_tracking_tables(con) -> None:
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
            "special_category": "TEXT",
            "is_ayrd": "INTEGER DEFAULT 0",
            "allowed_primary_bin": "INTEGER DEFAULT 0",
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
            "from_special_category": "TEXT",
            "to_special_category": "TEXT",
            "from_is_ayrd": "INTEGER DEFAULT 0",
            "to_is_ayrd": "INTEGER DEFAULT 0",
            "from_allowed_primary_bin": "INTEGER DEFAULT 0",
            "to_allowed_primary_bin": "INTEGER DEFAULT 0",
            "detected_at": "TEXT",
            "duration_seconds": "REAL DEFAULT 0",
            "raw_json": "TEXT",
        }

        _add_missing_columns(con, "material_status_current", current_required_columns)
        _add_missing_columns(con, "material_status_transitions", transitions_required_columns)

        con.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_material_status_transitions_detected_at
            ON material_status_transitions (detected_at)
        """))

        con.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_material_status_transitions_material_key
            ON material_status_transitions (material_key)
        """))

    def _item_raw_json(item: dict[str, Any]) -> str:
        safe_item = dict(item)

        if isinstance(safe_item.get("entry_dt"), datetime):
            safe_item["entry_dt"] = safe_item["entry_dt"].isoformat()

        return json.dumps(safe_item, ensure_ascii=False)

    def _save_snapshot_and_record_transitions(items: list[dict[str, Any]], now_iso: str) -> dict[str, Any]:
        inserted = 0
        updated = 0
        transitions_created = 0
        wip_to_fg_created = 0
        baseline_created = False

        # Primary stock AND special coil types (CTL, HR Slitter, HR Slitted, PSFS)
        # all participate in WIP -> FG conversion and TAT tracking.
        # Rows with non-standard bins (e.g. numeric bins for CTL coils) are also
        # included so their status transitions are recorded correctly.
        tracking_items = [
            item for item in items
            if (
                item.get("allowed_primary_bin")
                or item.get("is_ctl_coil")
                or item.get("is_hr_slitter_coil")
                or item.get("is_hr_slitted_coil")
                or item.get("is_psfs_coil")
            )
            and not item.get("special_category")
            and not item.get("is_ayrd")
        ]

        latest_tracking_items = _latest_items_by_key(tracking_items)

        with engine.begin() as con:
            _create_tracking_tables(con)

            existing_count = con.execute(
                text("SELECT COUNT(*) FROM material_status_current")
            ).scalar()

            baseline_created = int(existing_count or 0) == 0

            for item in latest_tracking_items:
                material_key = item["material_key"]

                existing = con.execute(
                    text("""
                        SELECT material_key, material_status, category, special_category,
                               is_ayrd, allowed_primary_bin,
                               status_started_at, first_seen_at, last_seen_at
                        FROM material_status_current
                        WHERE material_key = :material_key
                    """),
                    {"material_key": material_key},
                ).mappings().fetchone()

                if not existing:
                    con.execute(
                        text("""
                            INSERT INTO material_status_current (
                                material_key, pk_mat_batch, so_item, batch, material_number,
                                qty, slocation, batch_storage_bin, bin_family,
                                material_status, category, special_category, is_ayrd,
                                allowed_primary_bin,
                                status_started_at, first_seen_at, last_seen_at,
                                source_row_index, raw_json
                            )
                            VALUES (
                                :material_key, :pk_mat_batch, :so_item, :batch, :material_number,
                                :qty, :slocation, :batch_storage_bin, :bin_family,
                                :material_status, :category, :special_category, :is_ayrd,
                                :allowed_primary_bin,
                                :status_started_at, :first_seen_at, :last_seen_at,
                                :source_row_index, :raw_json
                            )
                        """),
                        {
                            "material_key": material_key,
                            "pk_mat_batch": item["pk_mat_batch"],
                            "so_item": item["so_item"],
                            "batch": item["batch"],
                            "material_number": item["material_number"],
                            "qty": item["qty"],
                            "slocation": item["slocation"],
                            "batch_storage_bin": item["batch_storage_bin"],
                            "bin_family": item["bin_family"],
                            "material_status": item["material_status"],
                            "category": item["category"],
                            "special_category": item["special_category"],
                            "is_ayrd": 1 if item["is_ayrd"] else 0,
                            "allowed_primary_bin": 1 if item["allowed_primary_bin"] else 0,
                            "status_started_at": now_iso,
                            "first_seen_at": now_iso,
                            "last_seen_at": now_iso,
                            "source_row_index": item["source_row_index"],
                            "raw_json": _item_raw_json(item),
                        },
                    )
                    inserted += 1
                    continue

                old_status = existing["material_status"] or ""
                old_category = existing["category"] or ""
                old_special = existing["special_category"] or ""
                old_is_ayrd = int(existing["is_ayrd"] or 0)
                old_allowed_primary_bin = int(existing["allowed_primary_bin"] or 0)
                old_status_started_at = existing["status_started_at"] or now_iso
                old_first_seen_at = existing["first_seen_at"] or now_iso

                new_status = item["material_status"]
                new_category = item["category"]
                new_special = item["special_category"]
                new_is_ayrd = 1 if item["is_ayrd"] else 0
                new_allowed_primary_bin = 1 if item["allowed_primary_bin"] else 0

                status_changed = (
                    old_status != new_status
                    or old_category != new_category
                    or old_special != new_special
                    or old_is_ayrd != new_is_ayrd
                    or old_allowed_primary_bin != new_allowed_primary_bin
                )

                duration_seconds = 0.0

                if status_changed:
                    try:
                        started_dt = datetime.fromisoformat(old_status_started_at)
                        if started_dt.tzinfo is None:
                            started_dt = started_dt.replace(tzinfo=IST_TZ)
                        duration_seconds = max(
                            0.0,
                            (_now_ist() - started_dt.astimezone(IST_TZ)).total_seconds(),
                        )
                    except Exception:
                        duration_seconds = 0.0

                    con.execute(
                        text("""
                            INSERT INTO material_status_transitions (
                                material_key, pk_mat_batch, so_item, batch, material_number,
                                qty, slocation, batch_storage_bin, bin_family,
                                from_status, to_status, from_category, to_category,
                                from_special_category, to_special_category,
                                from_is_ayrd, to_is_ayrd,
                                from_allowed_primary_bin, to_allowed_primary_bin,
                                detected_at, duration_seconds, raw_json
                            )
                            VALUES (
                                :material_key, :pk_mat_batch, :so_item, :batch, :material_number,
                                :qty, :slocation, :batch_storage_bin, :bin_family,
                                :from_status, :to_status, :from_category, :to_category,
                                :from_special_category, :to_special_category,
                                :from_is_ayrd, :to_is_ayrd,
                                :from_allowed_primary_bin, :to_allowed_primary_bin,
                                :detected_at, :duration_seconds, :raw_json
                            )
                        """),
                        {
                            "material_key": material_key,
                            "pk_mat_batch": item["pk_mat_batch"],
                            "so_item": item["so_item"],
                            "batch": item["batch"],
                            "material_number": item["material_number"],
                            "qty": item["qty"],
                            "slocation": item["slocation"],
                            "batch_storage_bin": item["batch_storage_bin"],
                            "bin_family": item["bin_family"],
                            "from_status": old_status,
                            "to_status": new_status,
                            "from_category": old_category,
                            "to_category": new_category,
                            "from_special_category": old_special,
                            "to_special_category": new_special,
                            "from_is_ayrd": old_is_ayrd,
                            "to_is_ayrd": new_is_ayrd,
                            "from_allowed_primary_bin": old_allowed_primary_bin,
                            "to_allowed_primary_bin": new_allowed_primary_bin,
                            "detected_at": now_iso,
                            "duration_seconds": duration_seconds,
                            "raw_json": _item_raw_json(item),
                        },
                    )

                    transitions_created += 1

                    if (
                        old_category == "WIP"
                        and new_category == "FG"
                        and not old_special
                        and not new_special
                        and old_is_ayrd == 0
                        and new_is_ayrd == 0
                        and old_allowed_primary_bin == 1
                        and new_allowed_primary_bin == 1
                    ):
                        wip_to_fg_created += 1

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
                            special_category = :special_category,
                            is_ayrd = :is_ayrd,
                            allowed_primary_bin = :allowed_primary_bin,
                            status_started_at = :status_started_at,
                            first_seen_at = :first_seen_at,
                            last_seen_at = :last_seen_at,
                            source_row_index = :source_row_index,
                            raw_json = :raw_json
                        WHERE material_key = :material_key
                    """),
                    {
                        "material_key": material_key,
                        "pk_mat_batch": item["pk_mat_batch"],
                        "so_item": item["so_item"],
                        "batch": item["batch"],
                        "material_number": item["material_number"],
                        "qty": item["qty"],
                        "slocation": item["slocation"],
                        "batch_storage_bin": item["batch_storage_bin"],
                        "bin_family": item["bin_family"],
                        "material_status": new_status,
                        "category": new_category,
                        "special_category": new_special,
                        "is_ayrd": new_is_ayrd,
                        "allowed_primary_bin": new_allowed_primary_bin,
                        "status_started_at": now_iso if status_changed else old_status_started_at,
                        "first_seen_at": old_first_seen_at,
                        "last_seen_at": now_iso,
                        "source_row_index": item["source_row_index"],
                        "raw_json": _item_raw_json(item),
                    },
                )

                updated += 1

        return {
            "baseline_created": baseline_created,
            "inserted": inserted,
            "updated": updated,
            "transitions_created": transitions_created,
            "wip_to_fg_created": wip_to_fg_created,
        }

    def _date_range_today(now_ist: datetime) -> tuple[datetime, datetime, str, str]:
        start_dt = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = start_dt + timedelta(days=1)
        return start_dt, end_dt, start_dt.isoformat(), end_dt.isoformat()

    def _build_conversion_trends(now_ist: datetime) -> dict[str, Any]:
        week_dates = [
            (now_ist - timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(6, -1, -1)
        ]
        day_hours = [str(i).zfill(2) for i in range(24)]

        week_fg_map = {d: 0.0 for d in week_dates}
        week_fg_count_map = {d: 0 for d in week_dates}
        week_wip_map = {d: 0.0 for d in week_dates}
        week_wip_count_map = {d: 0 for d in week_dates}
        day_fg_map = {h: 0.0 for h in day_hours}
        day_fg_count_map = {h: 0 for h in day_hours}
        day_wip_map = {h: 0.0 for h in day_hours}
        day_wip_count_map = {h: 0 for h in day_hours}

        today_start_dt, today_end_dt, _today_start_iso, today_end_iso = _date_range_today(now_ist)
        week_start_iso = (today_start_dt - timedelta(days=6)).isoformat()

        # Ensure today_start_dt and today_end_dt are timezone-aware (IST) for
        # safe comparison against detected_at values read from SQLite.
        if today_start_dt.tzinfo is None:
            today_start_dt = today_start_dt.replace(tzinfo=IST_TZ)
        if today_end_dt.tzinfo is None:
            today_end_dt = today_end_dt.replace(tzinfo=IST_TZ)

        with engine.begin() as con:
            _create_tracking_tables(con)

            rows = con.execute(
                text("""
                    SELECT qty, detected_at, from_category, to_category
                    FROM material_status_transitions
                    WHERE (
                        (from_category = 'WIP' AND to_category = 'FG')
                        OR (from_category = 'FG'  AND to_category = 'WIP')
                        OR (from_category = 'BLANK' AND to_category = 'WIP')
                        OR (from_category = 'BLANK' AND to_category = 'FG')
                    )
                      AND COALESCE(from_special_category, '') = ''
                      AND COALESCE(to_special_category, '') = ''
                      AND COALESCE(from_is_ayrd, 0) = 0
                      AND COALESCE(to_is_ayrd, 0) = 0
                      AND detected_at >= :week_start
                      AND detected_at < :tomorrow_start
                """),
                {
                    "week_start": week_start_iso,
                    "tomorrow_start": today_end_iso,
                },
            ).mappings().fetchall()

        for row in rows:
            detected_at = row["detected_at"]
            qty = float(row["qty"] or 0.0)
            from_cat = row["from_category"] or ""
            to_cat = row["to_category"] or ""

            try:
                dt = datetime.fromisoformat(detected_at)
                # If stored as naive, assume IST (same timezone the server uses)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=IST_TZ)
                # Normalise to IST for bucketing
                dt = dt.astimezone(IST_TZ)
            except Exception:
                continue

            date_str = dt.strftime("%Y-%m-%d")
            hour_str = dt.strftime("%H")

            is_fg_conversion = (to_cat == "FG")
            is_wip_conversion = (to_cat == "WIP")

            if is_fg_conversion:
                if date_str in week_fg_map:
                    week_fg_map[date_str] += qty
                    week_fg_count_map[date_str] += 1
                if today_start_dt <= dt < today_end_dt:
                    if hour_str in day_fg_map:
                        day_fg_map[hour_str] += qty
                        day_fg_count_map[hour_str] += 1

            if is_wip_conversion:
                if date_str in week_wip_map:
                    week_wip_map[date_str] += qty
                    week_wip_count_map[date_str] += 1
                if today_start_dt <= dt < today_end_dt:
                    if hour_str in day_wip_map:
                        day_wip_map[hour_str] += qty
                        day_wip_count_map[hour_str] += 1

        week_fg = [round(week_fg_map[d], 2) for d in week_dates]
        week_fg_counts = [week_fg_count_map[d] for d in week_dates]
        week_wip = [round(week_wip_map[d], 2) for d in week_dates]
        week_wip_counts = [week_wip_count_map[d] for d in week_dates]
        day_fg = [round(day_fg_map[h], 2) for h in day_hours]
        day_fg_counts = [day_fg_count_map[h] for h in day_hours]
        day_wip = [round(day_wip_map[h], 2) for h in day_hours]
        day_wip_counts = [day_wip_count_map[h] for h in day_hours]

        return {
            "today_fg": round(sum(day_fg), 2),
            "today_wip": round(sum(day_wip), 2),
            "today_fg_count": sum(day_fg_counts),
            "week_labels": [
                datetime.strptime(d, "%Y-%m-%d").strftime("%b %d")
                for d in week_dates
            ],
            "week_fg": week_fg,
            "week_wip": week_wip,
            "week_fg_count": week_fg_counts,
            "day_labels": [f"{h}:00" for h in day_hours],
            "day_fg": day_fg,
            "day_wip": day_wip,
            "day_fg_count": day_fg_counts,
        }

    def _build_tat_kpis() -> list[dict[str, Any]]:
        with engine.begin() as con:
            _create_tracking_tables(con)

            rows = con.execute(
                text("""
                    SELECT material_key, pk_mat_batch, batch, material_number, qty,
                           slocation, batch_storage_bin,
                           from_status, to_status, from_category, to_category,
                           detected_at, duration_seconds
                    FROM material_status_transitions
                    WHERE COALESCE(from_special_category, '') = ''
                      AND COALESCE(to_special_category, '') = ''
                      AND COALESCE(from_is_ayrd, 0) = 0
                      AND COALESCE(to_is_ayrd, 0) = 0
                      AND COALESCE(from_allowed_primary_bin, 0) = 1
                      AND COALESCE(to_allowed_primary_bin, 0) = 1
                      AND from_category IN ('WIP', 'FG', 'BLANK')
                      AND to_category IN ('WIP', 'FG', 'BLANK')
                    ORDER BY detected_at DESC
                    LIMIT 5000
                """)
            ).mappings().fetchall()

        transition_map: dict[str, list[dict[str, Any]]] = {}

        for row in rows:
            from_status = row["from_status"] or "Blank"
            to_status = row["to_status"] or "Blank"
            transition = f"{from_status} → {to_status}"

            record = {
                "item_id": row["pk_mat_batch"] or row["batch"] or row["material_key"],
                "batch": row["batch"] or "",
                "material_number": row["material_number"] or "",
                "seconds": float(row["duration_seconds"] or 0.0),
                "display": _format_duration(row["duration_seconds"]),
                "bin": row["batch_storage_bin"] or "",
                "slocation": row["slocation"] or "",
                "customer": "",
                "weight": round(float(row["qty"] or 0.0), 2),
                "detected_at": row["detected_at"] or "",
            }

            transition_map.setdefault(transition, []).append(record)

        tat_kpis: list[dict[str, Any]] = []

        for transition, records in transition_map.items():
            if not records:
                continue

            avg_seconds = sum(float(r["seconds"] or 0.0) for r in records) / len(records)
            total_weight = sum(float(r["weight"] or 0.0) for r in records)

            records.sort(key=lambda x: float(x["seconds"] or 0.0), reverse=True)

            tat_kpis.append({
                "transition": transition,
                "avg_duration": _format_duration(avg_seconds),
                "occurrences": len(records),
                "total_weight": round(total_weight, 2),
                "records": records,
                "avg_seconds_raw": avg_seconds,
            })

        tat_kpis.sort(key=lambda x: float(x["avg_seconds_raw"] or 0.0), reverse=True)
        return tat_kpis

    def _new_bucket() -> dict[str, Any]:
        return {
            "count": 0,
            "weight": 0.0,
            "auction_yard_count": 0,
            "auction_yard_weight": 0.0,
            "items": [],
            "auction_yard_items": [],
        }

    def _add_bucket(summary: dict[str, Any], key: str, item: dict[str, Any]) -> None:
        if key not in summary:
            summary[key] = _new_bucket()

        clean_item = {
            "plate_id": item["pk_mat_batch"] or item["batch"] or item["row_unique_key"],
            "material_key": item["material_key"],
            "row_unique_key": item["row_unique_key"],
            "pk_mat_batch": item["pk_mat_batch"],
            "batch": item["batch"],
            "material_number": item["material_number"],
            "bin": item["batch_storage_bin"],
            "slocation": item["slocation"],
            "weight": round(float(item["qty"] or 0.0), 2),
            "qty": round(float(item["qty"] or 0.0), 2),
            "material_status": item["material_status"],
            "special_category": item["special_category"],
            "display_group": _special_label(item["special_category"]),
            "entry_time": item["time_raw"],
            "source_row_index": item["source_row_index"],
        }

        if item["is_ayrd"]:
            summary[key]["auction_yard_count"] += 1
            summary[key]["auction_yard_weight"] += float(item["qty"] or 0.0)
            summary[key]["auction_yard_items"].append(clean_item)
        else:
            summary[key]["count"] += 1
            summary[key]["weight"] += float(item["qty"] or 0.0)
            summary[key]["items"].append(clean_item)

    def _finalize_bucket_summary(summary: dict[str, Any]) -> dict[str, Any]:
        for key, value in summary.items():
            value["label"] = _special_label(key)
            value["weight"] = round(float(value["weight"] or 0.0), 2)
            value["auction_yard_weight"] = round(float(value["auction_yard_weight"] or 0.0), 2)
            value["total_including_auction_yard_weight"] = round(
                value["weight"] + value["auction_yard_weight"],
                2,
            )
            value["display"] = (
                f"{value['weight']:.2f} Tons "
                f"(Auction Yard: {value['auction_yard_weight']:.2f} Tons)"
            )
        return summary

    def _empty_response(error_message: str):
        now_ist = _now_ist()
        week_dates = [
            (now_ist - timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(6, -1, -1)
        ]
        day_hours = [str(i).zfill(2) for i in range(24)]

        return jsonify({
            "summary": {
                "fg_avg_age": "--",
                "wip_avg_age": "--",
                "fg_total_weight": 0,
                "wip_total_weight": 0,
                "total_fg": 0,
                "total_wip": 0,
                "total_ctl_coils": 0,
                "ctl_coil_total_weight": 0,
                "total_hr_slitter_coils": 0,
                "hr_slitter_coil_total_weight": 0,
                "total_hr_slitted_coils": 0,
                "hr_slitted_coil_total_weight": 0,
                "psfs_coil_count": 0,
                "psfs_coil_total_weight": 0,
                "blank_total_weight": 0,
                "total_blank": 0,
                "auction_yard_total_weight": 0,
                "auction_yard_count": 0,
                "defective_total_weight": 0,
                "defective_count": 0,
                "defective_auction_yard_weight": 0,
                "defective_auction_yard_count": 0,
                "mix_plate_total_weight": 0,
                "mix_plate_count": 0,
                "mix_plate_auction_yard_weight": 0,
                "mix_plate_auction_yard_count": 0,
                "end_cut_total_weight": 0,
                "end_cut_count": 0,
                "end_cut_auction_yard_weight": 0,
                "end_cut_auction_yard_count": 0,
            },
            "trends": {
                "today_fg": 0,
                "today_wip": 0,
                "today_fg_count": 0,
                "week_labels": [
                    datetime.strptime(d, "%Y-%m-%d").strftime("%b %d")
                    for d in week_dates
                ],
                "week_fg": [0 for _ in week_dates],
                "week_wip": [0 for _ in week_dates],
                "day_labels": [f"{h}:00" for h in day_hours],
                "day_fg": [0 for _ in day_hours],
                "day_wip": [0 for _ in day_hours],
            },
            "inventory": [],
            "tat_kpis": [],
            "special_summary": {},
            "bin_summary": {},
            "tracking_since": "Google Sheet CSV + SQLite transition tracking",
            "source": "google_sheet_csv",
            "source_url": GOOGLE_SHEET_CSV_URL,
            "source_error": error_message,
        })

    @app.get("/material-status", endpoint="material_status_page")
    def material_status_page():
        return render_template("material_status.html")

    def _build_material_status_payload() -> dict[str, Any]:
        """Do the FULL expensive Material Status computation (parse rows,
        sync material_status_current/transitions, compute summary/inventory/
        trends/TAT) and return a plain JSON-able dict. This is the only
        place that performs the per-row SQLite synchronization — callers
        are _build_and_publish_payload() (via the sync lock + version
        guard) and nothing else. Raises on failure; caller decides what to
        keep as the previous prepared payload."""
        now_ist = _now_ist()
        now_iso = _iso_ist(now_ist)

        raw_rows = _fetch_csv_rows()
        source_error = _csv_cache.get("error")

        parsed_items: list[dict[str, Any]] = []

        for idx, row in enumerate(raw_rows):
            item = _row_to_item(row, idx)
            if item is not None:
                parsed_items.append(item)

        tracking_debug = _save_snapshot_and_record_transitions(parsed_items, now_iso)

        inventory: list[dict[str, Any]] = []

        fg_count = 0
        fg_total_weight = 0.0
        fg_total_seconds = 0.0
        fg_age_count = 0

        wip_count = 0
        wip_total_weight = 0.0
        wip_total_seconds = 0.0
        wip_age_count = 0

        blank_count = 0
        blank_total_weight = 0.0

        ctl_coil_count = 0
        ctl_coil_total_weight = 0.0

        hr_slitter_coil_count = 0
        hr_slitter_coil_total_weight = 0.0

        hr_slitted_coil_count = 0
        hr_slitted_coil_total_weight = 0.0

        psfs_coil_count = 0
        psfs_coil_total_weight = 0.0

        auction_yard_count = 0
        auction_yard_weight = 0.0

        special_summary: dict[str, Any] = {}
        bin_summary: dict[str, Any] = {}

        for item in parsed_items:
            qty = float(item["qty"] or 0.0)
            category = item["category"]
            special_category = item["special_category"]
            is_ayrd = bool(item["is_ayrd"])
            allowed_primary_bin = bool(item["allowed_primary_bin"])

            age_seconds = None
            entry_dt = item.get("entry_dt")

            if isinstance(entry_dt, datetime):
                age_seconds = max(0.0, (now_ist - entry_dt.astimezone(IST_TZ)).total_seconds())

            if is_ayrd:
                auction_yard_count += 1
                auction_yard_weight += qty

            if item.get("is_ctl_coil"):
                ctl_coil_count += 1
                ctl_coil_total_weight += qty

            if item.get("is_hr_slitter_coil"):
                hr_slitter_coil_count += 1
                hr_slitter_coil_total_weight += qty

            if item.get("is_hr_slitted_coil"):
                hr_slitted_coil_count += 1
                hr_slitted_coil_total_weight += qty

            if item.get("is_psfs_coil"):
                psfs_coil_count += 1
                psfs_coil_total_weight += qty

            if special_category:
                _add_bucket(special_summary, special_category, item)
            elif is_ayrd:
                pass
            elif allowed_primary_bin and category == "FG":
                fg_count += 1
                fg_total_weight += qty

                if age_seconds is not None:
                    fg_total_seconds += age_seconds
                    fg_age_count += 1

            elif allowed_primary_bin and category == "WIP":
                wip_count += 1
                wip_total_weight += qty

                if age_seconds is not None:
                    wip_total_seconds += age_seconds
                    wip_age_count += 1

            elif allowed_primary_bin and category == "BLANK":
                blank_count += 1
                blank_total_weight += qty

            if (
                allowed_primary_bin
                and not special_category
                and not is_ayrd
                and category in {"FG", "WIP", "BLANK"}
            ):
                bin_key = item["bin_family"] or "UNKNOWN"

                if bin_key not in bin_summary:
                    bin_summary[bin_key] = {
                        "fg_count": 0,
                        "fg_weight": 0.0,
                        "wip_count": 0,
                        "wip_weight": 0.0,
                        "blank_count": 0,
                        "blank_weight": 0.0,
                    }

                if category == "FG":
                    bin_summary[bin_key]["fg_count"] += 1
                    bin_summary[bin_key]["fg_weight"] += qty
                elif category == "WIP":
                    bin_summary[bin_key]["wip_count"] += 1
                    bin_summary[bin_key]["wip_weight"] += qty
                elif category == "BLANK":
                    bin_summary[bin_key]["blank_count"] += 1
                    bin_summary[bin_key]["blank_weight"] += qty

            display_status = item["material_status"]
            if category == "BLANK":
                display_status = ""

            display_group = category
            display_group_label = display_status or "Blank Material Status"

            if special_category:
                display_group = special_category
                display_group_label = _special_label(special_category)
            elif is_ayrd:
                display_group = "AUCTION_YARD"
                display_group_label = "Auction Yard"

            inventory.append({
                "plate_id": item["pk_mat_batch"] or item["batch"] or item["row_unique_key"],
                "material_key": item["material_key"],
                "row_unique_key": item["row_unique_key"],
                "pk_mat_batch": item["pk_mat_batch"],
                "so_item": item["so_item"],
                "batch": item["batch"],
                "material_number": item["material_number"],
                "type": item["material_number"] or "N/A",
                "customer": "",
                "bin": item["batch_storage_bin"],
                "bin_family": item["bin_family"],
                "slocation": item["slocation"],
                "weight": round(qty, 2),
                "qty": round(qty, 2),
                "material_status": display_status,
                "category": category,
                "display_group": display_group,
                "display_group_label": display_group_label,
                "special_category": special_category,
                "special_label": _special_label(special_category),
                "is_fg": allowed_primary_bin and category == "FG" and not special_category and not is_ayrd,
                "is_wip": allowed_primary_bin and category == "WIP" and not special_category and not is_ayrd,
                "is_blank": allowed_primary_bin and category == "BLANK" and not special_category and not is_ayrd,
                "is_ayrd": is_ayrd,
                "allowed_primary_bin": allowed_primary_bin,
                "is_ctl_coil": bool(item.get("is_ctl_coil")),
                "is_hr_slitter_coil": bool(item.get("is_hr_slitter_coil")),
                "is_hr_slitted_coil": bool(item.get("is_hr_slitted_coil")),
                "is_psfs_coil": bool(item.get("is_psfs_coil")),
                "age_display": _format_duration(age_seconds),
                "dimensions": "N/A",
                "pieces": 1,
                "entry_time": item["time_raw"],
                "source_row_index": item["source_row_index"],
            })

        fg_avg_display = (
            _format_duration(fg_total_seconds / fg_age_count)
            if fg_age_count > 0
            else "--"
        )

        wip_avg_display = (
            _format_duration(wip_total_seconds / wip_age_count)
            if wip_age_count > 0
            else "--"
        )

        for _bin_key, values in bin_summary.items():
            values["fg_weight"] = round(float(values["fg_weight"] or 0.0), 2)
            values["wip_weight"] = round(float(values["wip_weight"] or 0.0), 2)
            values["blank_weight"] = round(float(values["blank_weight"] or 0.0), 2)

        special_summary = _finalize_bucket_summary(special_summary)

        defective_keys = ["DEFECTIVE", "PLATE_DEFECTIVE", "COIL_DEFECTIVE"]

        defective_total_weight = round(
            sum(special_summary.get(k, {}).get("weight", 0.0) for k in defective_keys),
            2,
        )
        defective_count = sum(
            special_summary.get(k, {}).get("count", 0) for k in defective_keys
        )
        defective_ay_weight = round(
            sum(special_summary.get(k, {}).get("auction_yard_weight", 0.0) for k in defective_keys),
            2,
        )
        defective_ay_count = sum(
            special_summary.get(k, {}).get("auction_yard_count", 0) for k in defective_keys
        )

        mix_summary = special_summary.get("P_MIX", _new_bucket())
        endcut_summary = special_summary.get("END_CUT", _new_bucket())

        trends = _build_conversion_trends(now_ist)
        tat_kpis = _build_tat_kpis()

        return {
            "summary": {
                "fg_avg_age": fg_avg_display,
                "wip_avg_age": wip_avg_display,
                "fg_total_weight": round(fg_total_weight, 2),
                "wip_total_weight": round(wip_total_weight, 2),
                "total_fg": fg_count,
                "total_wip": wip_count,

                "total_ctl_coils": ctl_coil_count,
                "ctl_coil_total_weight": round(ctl_coil_total_weight, 2),

                "total_hr_slitter_coils": hr_slitter_coil_count,
                "hr_slitter_coil_total_weight": round(hr_slitter_coil_total_weight, 2),

                "total_hr_slitted_coils": hr_slitted_coil_count,
                "hr_slitted_coil_total_weight": round(hr_slitted_coil_total_weight, 2),

                "psfs_coil_count": psfs_coil_count,
                "psfs_coil_total_weight": round(psfs_coil_total_weight, 2),

                # Blank Material_Status rows are intentionally excluded from FG/WIP.
                # Their business logic will be added later.
                "blank_total_weight": round(blank_total_weight, 2),
                "total_blank": blank_count,

                "auction_yard_total_weight": round(auction_yard_weight, 2),
                "auction_yard_count": auction_yard_count,

                "defective_total_weight": defective_total_weight,
                "defective_count": defective_count,
                "defective_auction_yard_weight": defective_ay_weight,
                "defective_auction_yard_count": defective_ay_count,

                "mix_plate_total_weight": round(float(mix_summary.get("weight", 0.0)), 2),
                "mix_plate_count": int(mix_summary.get("count", 0)),
                "mix_plate_auction_yard_weight": round(float(mix_summary.get("auction_yard_weight", 0.0)), 2),
                "mix_plate_auction_yard_count": int(mix_summary.get("auction_yard_count", 0)),

                "end_cut_total_weight": round(float(endcut_summary.get("weight", 0.0)), 2),
                "end_cut_count": int(endcut_summary.get("count", 0)),
                "end_cut_auction_yard_weight": round(float(endcut_summary.get("auction_yard_weight", 0.0)), 2),
                "end_cut_auction_yard_count": int(endcut_summary.get("auction_yard_count", 0)),
            },
            "trends": trends,
            "inventory": inventory,
            "tat_kpis": tat_kpis,
            "tracking_since": "Google Sheet CSV + SQLite transition tracking",
            "source": "google_sheet_csv",
            "source_url": GOOGLE_SHEET_CSV_URL,
            "source_error": source_error,
            "special_summary": special_summary,
            "bin_summary": bin_summary,
            "allowed_bins": sorted(ALLOWED_BIN_PREFIXES),
            "debug": {
                "raw_csv_rows": len(raw_rows),
                "rows_after_relevant_filter": len(parsed_items),
                "baseline_created": tracking_debug["baseline_created"],
                "snapshot_inserted": tracking_debug["inserted"],
                "snapshot_updated": tracking_debug["updated"],
                "transitions_created_this_call": tracking_debug["transitions_created"],
                "wip_to_fg_created_this_call": tracking_debug["wip_to_fg_created"],
                "cache_seconds": CSV_CACHE_SECONDS,
                "today_ist": now_ist.strftime("%Y-%m-%d"),
                "now_ist": now_iso,
            },
        }

    def _do_sync_and_publish() -> None:
        """Actually run the expensive build and publish it. Caller MUST
        already hold _material_status_sync_lock. Never overwrites a good
        prepared payload with a failure — only records the error."""
        current_version = yard_google_sheets.get_source_version()
        try:
            payload = _build_material_status_payload()
            _prepared["payload"] = payload
            _prepared["source_version"] = current_version
            _prepared["built_at"] = time.time()
            _prepared["build_error"] = None
        except Exception as exc:
            _prepared["build_error"] = str(exc)

    def _trigger_background_sync_if_stale() -> None:
        """Non-blocking: if the source snapshot has moved on since the last
        prepared payload and nobody else is syncing right now, spawn ONE
        background daemon thread to do the sync. NEVER performs the sync
        inline and NEVER blocks the caller — safe to call from a request
        handler on every GET."""
        current_version = yard_google_sheets.get_source_version()
        if _prepared["payload"] is not None and _prepared["source_version"] == current_version:
            return  # this exact snapshot has already been processed

        acquired = _material_status_sync_lock.acquire(blocking=False)
        if not acquired:
            return  # a sync (background loop or another request) is already running

        def _worker():
            try:
                # Re-check inside the lock: another thread may have just
                # finished processing this exact version while we waited.
                cv = yard_google_sheets.get_source_version()
                if _prepared["payload"] is None or _prepared["source_version"] != cv:
                    _do_sync_and_publish()
            finally:
                _material_status_sync_lock.release()

        threading.Thread(target=_worker, name="material-status-sync", daemon=True).start()

    @app.get("/api/material_status_data")
    def api_material_status_data():
        if _prepared["payload"] is None:
            # Cold start: nothing prepared yet (the background loop hasn't
            # completed its first cycle). Build once, blocking, so the very
            # first request after process startup still gets real data.
            # Every subsequent request is a pure read of the prepared
            # payload and never touches Google or does bulk SQLite work.
            with _material_status_sync_lock:
                if _prepared["payload"] is None:
                    try:
                        payload = _build_material_status_payload()
                        _prepared["payload"] = payload
                        _prepared["source_version"] = yard_google_sheets.get_source_version()
                        _prepared["built_at"] = time.time()
                        _prepared["build_error"] = None
                    except Exception as exc:
                        return _empty_response(str(exc))
        else:
            # Ordinary path: opportunistically kick a background sync if the
            # source snapshot has moved on. This call NEVER blocks and
            # NEVER performs the sync itself — it only starts a background
            # thread when needed. The browser always gets an immediate
            # response built from the last prepared payload.
            _trigger_background_sync_if_stale()

        return jsonify(_prepared["payload"])

    # ------------------------------------------------------------------
    # Background refresh — keeps transition tracking up to date even when
    # nobody is actively loading the page, so Live Conversion Trends are
    # accurate regardless of user activity.
    # Runs every 2 minutes as a daemon thread (dies automatically when
    # the Flask process exits). Only one thread is started per process.
    # ------------------------------------------------------------------

    BACKGROUND_REFRESH_INTERVAL_SECONDS = 120  # 2 minutes

    def _background_snapshot_loop() -> None:
        """Periodically ensure the prepared Material Status payload reflects
        the current Google source_version. This is a plain wall-clock
        safety net so Live Conversion Trends stay current even when nobody
        is loading the page; ordinary GET traffic also triggers the same
        version-guarded sync (see _trigger_background_sync_if_stale) so in
        practice this loop usually finds nothing to do."""
        # Give the Flask app a few seconds to finish starting up before the
        # first background cycle so the DB tables are guaranteed to exist.
        time.sleep(10)

        while True:
            try:
                current_version = yard_google_sheets.get_source_version()
                needs_sync = (
                    _prepared["payload"] is None
                    or _prepared["source_version"] != current_version
                )
                if needs_sync:
                    with _material_status_sync_lock:
                        # Re-check inside the lock: a request-triggered
                        # background sync may have just finished this exact
                        # version while we were waiting.
                        current_version = yard_google_sheets.get_source_version()
                        if _prepared["payload"] is None or _prepared["source_version"] != current_version:
                            _do_sync_and_publish()
            except Exception:
                # Never let an exception kill the background thread.
                pass

            time.sleep(BACKGROUND_REFRESH_INTERVAL_SECONDS)

    _bg_thread = threading.Thread(
        target=_background_snapshot_loop,
        name="material_status_bg_refresh",
        daemon=True,
    )
    _bg_thread.start()