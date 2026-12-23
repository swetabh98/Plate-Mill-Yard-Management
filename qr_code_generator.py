from __future__ import annotations

import csv
import io
import ipaddress
import hmac
import re
import unicodedata
import os
import socket
import yard_pg_db as sqlite3
import threading
import time
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from flask import jsonify, render_template, request, send_file, Response, session

import yard_google_sheets

LOG = logging.getLogger(__name__)

try:
    import qrcode
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # pragma: no cover
    qrcode = None
    Image = None
    ImageDraw = None
    ImageFont = None


QR_LABEL_BASE_URL = "http://rgh-yms.intrajindalsteel.in:8026"
QR_DB_PATH = os.getenv("YARD_DB_PATH", "yard_logic/yard_data.db")
QR_PUBLIC_BASE_URL = (os.getenv("QR_PUBLIC_BASE_URL") or "http://115.243.51.157:8026").rstrip("/")
QR_LOCAL_BASE_URL = (os.getenv("QR_LOCAL_BASE_URL") or "http://172.17.33.125:8026").rstrip("/")
# Kept only for display/debug purposes — actual fetching goes through the
# shared yard_google_sheets cache, not an independent download here.
QR_SHEET_CSV_URL = os.environ.get(
    "YARD_SHEET_CSV_URL",
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl/pub?output=csv",
)
UPDATE_BINNO_URL = "https://jspls4app2.jspl.com:44301/sap/bc/gui/sap/its/zlm01_plm?sap-client=900"
QR_TABLE = "qr_code_batches"
QR_LOGO_PATH = os.getenv("QR_LOGO_PATH", "static/jindal-logo.png")

# ── PRINTER CONFIGURATION ─────────────────────────────────────────────────────
# Program runs on server, users access from different PCs in local network.
# Printer selection is based on CLIENT PC IP, not server IP.
#
# Current mapping:
# PC 172.17.33.122 prints to printer 172.17.33.128
# PC 172.17.33.190 prints to printer 172.17.33.177 (Zebra ZT411, 300 DPI)
#
# If any PC IP changes, update only this mapping.
CLIENT_PRINTER_MAP = {
    "172.17.33.122": "172.17.33.86",
    "172.17.33.190": "172.17.33.177",
    "172.17.33.171": "172.17.33.135",
}

QR_DEFAULT_PRINTER_IP = (os.getenv("QR_DEFAULT_PRINTER_IP") or "172.17.33.128").strip()
QR_PRINTER_PORT = int(os.getenv("QR_PRINTER_PORT", "9100"))
QR_PRINTER_TIMEOUT = int(os.getenv("QR_PRINTER_TIMEOUT", "25"))
# TCP connection establishment should finish in a few seconds on the local
# LAN.  Keep the established-socket timeout unchanged for an actual ZPL send,
# but fail an unavailable printer promptly instead of occupying a Waitress
# worker for the former 25-second connect timeout.
QR_PRINTER_CONNECT_TIMEOUT = max(
    1.0, float(os.getenv("QR_PRINTER_CONNECT_TIMEOUT_SECONDS", "5") or "5")
)

# Optional server environment mapping format:
# QR_CLIENT_PRINTER_BINDINGS=172.17.33.45=172.17.33.128,172.17.33.82=172.17.33.67
QR_CLIENT_PRINTER_BINDINGS = (os.getenv("QR_CLIENT_PRINTER_BINDINGS") or "").strip()

# Names and fixed DPI are attached to client PCs, never to changing printer IPs.
# Preserve the deployed mappings and optional environment overrides until a
# setting is explicitly saved from the QR Generator screen.
PRINTER_PROFILES = {
    "CTL-3": {"client_ip": "172.17.33.122", "dpi": 600, "label": "Old PC / Printer"},
    "CTL-1": {"client_ip": "172.17.33.190", "dpi": 300, "label": "New PC / Printer"},
    "EF": {"client_ip": "172.17.33.171", "dpi": 300, "label": "EF Bay"},
    "AC": {"client_ip": "172.17.33.219", "dpi": 300, "label": "AC Bay"},
}
QR_PRINTER_SETTINGS_PIN = (os.getenv("QR_PRINTER_SETTINGS_PIN") or "").strip()

# Per-printer locks prevent same-printer job mixing.
_PRINTER_LOCKS: Dict[str, threading.Lock] = {}
_PRINTER_LOCKS_GUARD = threading.Lock()

# ── Zebra ZT411 is 600 DPI ──────────────────────────────────────────────────
PRINTER_DPI   = 600
LABEL_W_MM    = 100
LABEL_H_MM    =  75        # each of the two copies
PAGE_H_MM     = 150        # total page = 2 × 75 mm

def _mm_to_px(mm: float) -> int:
    return round(mm / 25.4 * PRINTER_DPI)

LABEL_W  = _mm_to_px(LABEL_W_MM)   # 2362
LABEL_H  = _mm_to_px(LABEL_H_MM)   # 1772
PAGE_H   = _mm_to_px(PAGE_H_MM)    # 3543

DISPLAY_FIELDS = [
    # New Google Sheet headings
    "SO_ITEM", "PK_Mat_batch", "Batch", "Material Number", "Qty", "Status",
    "SLocation", "Batch Storage Bin", "TimeOfEntry", "Material_Status", "MVT",

    # Older / detailed headings kept for backward compatibility and QR templates
    "Customer", "Object", "Material", "SO No", "StorageLocation",
    "DispMode", "FI_Rel_text", "SBU_RelStatus",
    "SoldToParty", "ShipToParty", "PaymentStatus", "V_EXT_GRADE", "BinNo",
    "V_LENGTH", "V_WIDTH", "V_THICKNESS", "V_PIECES", "V_INT_GRADE",
    "CustomerName", "CustomerCity", "EXT_GRADE",
    "Shiping Destination", "Aging Days", "Unres. Stock", "QUALITYREMARK",
    "Planning Material", "Sold-to Party Code", "Party Trnsp/Co. Trnsp",
    "Sold to party", "Ship to party", "Payment Status", "Bal2Bill",
]

SHEET_FIELD_ALIASES = {
    "Material": ["Material", "Material Number", "Material_Number", "Material No", "MaterialNo"],
    "Material Number": ["Material Number", "Material_Number", "Material", "Material No", "MaterialNo"],
    "BinNo": ["Batch Storage Bin", "Batch_Storage_Bin", "BinNo", "BIN_NO", "BIN", "Bin", "Storage Bin"],
    "Batch Storage Bin": ["Batch Storage Bin", "Batch_Storage_Bin", "BinNo", "BIN_NO", "BIN", "Bin", "Storage Bin"],
    "StorageLocation": ["SLocation", "S Location", "StorageLocation", "Storage Location", "SLOCATION"],
    "SLocation": ["SLocation", "S Location", "StorageLocation", "Storage Location", "SLOCATION"],
    "Qty": ["Qty", "QTY", "Quantity", "Weight", "WEIGHT", "Qty(Wt)", "Qty Wt"],
    "TimeOfEntry": ["TimeOfEntry", "Time Of Entry", "Entry Time", "Timestamp", "Created At", "Updated At"],
    "Material_Status": ["Material_Status", "Material Status", "MATERIAL_STATUS"],
    "PK_Mat_batch": ["PK_Mat_batch", "PK Mat Batch", "PK_MAT_BATCH", "pkmatbatch"],
    "SO_ITEM": ["SO_ITEM", "SO Item", "SOITEM"],
    "CustomerName": ["CustomerName", "Customer Name", "Ship to party Name", "Ship-to party Name", "ShipToPartyName", "Customer"],
    "CustomerCity": ["CustomerCity", "Ship to party City", "Ship-to party City"],
    "V_LENGTH": ["V_LENGTH", "BATCH-V_LENGTH", "Length", "V Length"],
    "V_WIDTH": ["V_WIDTH", "BATCH-V_WIDTH", "Width", "V Width"],
    "V_THICKNESS": ["V_THICKNESS", "BATCH-V_THICKNESS", "Thickness", "V Thickness"],
    "V_PIECES": ["V_PIECES", "BATCH-V_PIECES", "Pieces", "V Pieces"],
    "V_EXT_GRADE": ["V_EXT_GRADE", "BATCH-P_EXT_GRADE", "P_EXT_GRADE", "EXT_GRADE", "Grade"],
}

def _field_aliases(field: str) -> List[str]:
    aliases = SHEET_FIELD_ALIASES.get(field, [field])
    out: List[str] = []
    for alias in aliases + [field]:
        if alias and alias not in out:
            out.append(alias)
    return out

SEED_FIELDS = [
    "Batch", "V_LENGTH", "V_WIDTH", "V_THICKNESS", "V_PIECES", "V_EXT_GRADE",
]


IST = timezone(timedelta(hours=5, minutes=30))

def _utc_now_iso() -> str:
    return datetime.now(IST).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%S+05:30")


def _as_str(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _safe_slug(v: str) -> str:
    return quote(_as_str(v), safe="")


def _request_base_url() -> str:
    try:
        return (request.url_root or "").rstrip("/")
    except Exception:
        return ""


def _is_local_request(base_url: str) -> bool:
    b = _as_str(base_url).lower()
    return ("172.17." in b) or ("localhost" in b) or ("127.0.0.1" in b)


def _client_ip() -> str:
    try:
        forwarded = _as_str(request.headers.get("X-Forwarded-For"))
        if forwarded:
            return forwarded.split(",")[0].strip()

        real_ip = _as_str(request.headers.get("X-Real-IP"))
        if real_ip:
            return real_ip

        return _as_str(request.remote_addr)
    except Exception:
        return ""


def _parse_client_printer_bindings() -> Dict[str, str]:
    bindings: Dict[str, str] = {}

    for client_ip, printer_ip in CLIENT_PRINTER_MAP.items():
        client_ip = _as_str(client_ip)
        printer_ip = _as_str(printer_ip)
        if client_ip and printer_ip and not client_ip.startswith("PUT_"):
            bindings[client_ip] = printer_ip

    raw = _as_str(QR_CLIENT_PRINTER_BINDINGS)
    if raw:
        for item in raw.split(","):
            item = item.strip()
            if not item or "=" not in item:
                continue
            left, right = item.split("=", 1)
            client_ip = _as_str(left)
            printer_ip = _as_str(right)
            if client_ip and printer_ip:
                bindings[client_ip] = printer_ip

    return bindings


def _printer_profile_for_client(client_ip: str = "") -> str:
    client_ip = _as_str(client_ip or _client_ip())
    for profile, info in PRINTER_PROFILES.items():
        if info["client_ip"] == client_ip:
            return profile
    # Preserve the old fallback behaviour for non-configured PCs. An explicit
    # extra binding to the original CTL-1 printer was historically 203 DPI.
    mapped_ip = _parse_client_printer_bindings().get(client_ip, QR_DEFAULT_PRINTER_IP)
    if mapped_ip == "172.17.33.135":
        return "EF"
    return "CTL-1" if mapped_ip in ("172.17.33.67", "172.17.33.177") else "CTL-3"


def _qr_activity_location(client_ip: str = "") -> str:
    """Location attribution only. Unknown clients MUST NOT inherit the printer fallback."""
    known_ip = _as_str(client_ip or _client_ip())
    for location, profile in PRINTER_PROFILES.items():
        if known_ip == profile["client_ip"]:
            return location
    return "UNKNOWN"


def _saved_printer_ips() -> Dict[str, str]:
    # Called after register_qr_code_generator() has initialized the schema.
    try:
        con = _connect_db()
        try:
            rows = con.execute("SELECT profile, printer_ip FROM qr_printer_settings").fetchall()
            return {str(r["profile"]): str(r["printer_ip"]) for r in rows}
        finally:
            con.close()
    except Exception:
        LOG.exception("QR printer settings unavailable; using original printer mapping")
        return {}


def _effective_printer_settings() -> Dict[str, Dict[str, Any]]:
    base = _parse_client_printer_bindings()
    saved = _saved_printer_ips()
    return {
        profile: {
            "profile": profile,
            "client_ip": info["client_ip"],
            "printer_ip": saved.get(profile, "") if profile == "AC" else (saved.get(profile) or base.get(info["client_ip"]) or QR_DEFAULT_PRINTER_IP),
            "dpi": info["dpi"],
            "label": info["label"],
        }
        for profile, info in PRINTER_PROFILES.items()
    }


def _selected_printer_ip() -> str:
    client_ip = _client_ip()
    bindings = _parse_client_printer_bindings()
    # An explicit on-screen setting applies to its PC, regardless of the
    # printer's current address. It does not change the configured resolution.
    for profile, info in PRINTER_PROFILES.items():
        if client_ip == info["client_ip"]:
            return _effective_printer_settings()[profile]["printer_ip"]
    return bindings.get(client_ip, QR_DEFAULT_PRINTER_IP)


def _valid_printer_ip(value: Any) -> str:
    raw = _as_str(value)
    try:
        address = ipaddress.ip_address(raw)
        if not isinstance(address, ipaddress.IPv4Address) or not address.is_private or address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified:
            raise ValueError()
        return str(address)
    except ValueError as exc:
        raise ValueError("Enter a valid private LAN IPv4 printer address (e.g. 172.17.33.86).") from exc


def _settings_editor_allowed() -> bool:
    # Allow logged-in administrators, the existing CTL LAN or the local server.
    # A PIN can additionally be required with QR_PRINTER_SETTINGS_PIN.
    if session.get("is_admin"):
        return True
    try:
        ip = ipaddress.ip_address(_client_ip())
        return ip.is_loopback or ip in ipaddress.ip_network("172.17.33.0/24")
    except ValueError:
        return False


def _save_printer_settings(settings: Dict[str, str]) -> None:
    _init_db()
    con = _connect_db()
    try:
        con.execute("BEGIN IMMEDIATE")
        for profile in ("CTL-3", "CTL-1", "EF", "AC"):
            con.execute(
                """INSERT INTO qr_printer_settings (profile, printer_ip, updated_at)
                   VALUES (?, ?, ?) ON CONFLICT(profile) DO UPDATE SET
                   printer_ip=excluded.printer_ip, updated_at=excluded.updated_at""",
                (profile, settings[profile], _utc_now_iso()),
            )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _printer_lock(printer_ip: str) -> threading.Lock:
    with _PRINTER_LOCKS_GUARD:
        if printer_ip not in _PRINTER_LOCKS:
            _PRINTER_LOCKS[printer_ip] = threading.Lock()
        return _PRINTER_LOCKS[printer_ip]


def _send_zpl_to_printer(zpl: str) -> str:
    client_ip = _client_ip()
    printer_ip = _selected_printer_ip()

    if not printer_ip:
        raise RuntimeError(f"Printer IP is not configured for client {client_ip}. Enter the printer address in Printer Settings.")

    lock = _printer_lock(printer_ip)

    started = time.perf_counter()
    try:
        with lock:
            lock_wait = time.perf_counter() - started
            network_started = time.perf_counter()
            try:
                with socket.create_connection(
                    (printer_ip, QR_PRINTER_PORT), timeout=QR_PRINTER_CONNECT_TIMEOUT
                ) as s:
                    s.settimeout(QR_PRINTER_TIMEOUT)
                    s.sendall(zpl.encode("utf-8"))
            except socket.timeout:
                raise RuntimeError(
                    f"Timed out connecting to printer {printer_ip}:{QR_PRINTER_PORT} "
                    f"from server for client {client_ip}. Check printer power, LAN cable, IP address, "
                    f"and whether RAW port {QR_PRINTER_PORT} is enabled."
                )
            except OSError as e:
                raise RuntimeError(
                    f"Could not print to printer {printer_ip}:{QR_PRINTER_PORT} "
                    f"for client {client_ip}. Error: {e}"
                )
    except Exception:
        LOG.info(
            "PERF qr_print printer=%s lock_wait=%.3fs network=%.3fs total=%.3fs result=failed",
            printer_ip, lock_wait if "lock_wait" in locals() else 0.0,
            time.perf_counter() - network_started if "network_started" in locals() else 0.0,
            time.perf_counter() - started,
        )
        raise
    LOG.info(
        "PERF qr_print printer=%s lock_wait=%.3fs network=%.3fs total=%.3fs result=sent",
        printer_ip, lock_wait, time.perf_counter() - network_started, time.perf_counter() - started,
    )

    return printer_ip


def _gget(row: Dict[str, str], key: str) -> Optional[str]:
    want = key.lower().replace(" ", "").replace("_", "").replace("-", "").replace(".", "")
    for k, v in row.items():
        kk = str(k).strip().lower().replace(" ", "").replace("_", "").replace("-", "").replace(".", "")
        if kk == want:
            return v
    return None


def _pick_any(row: Dict[str, str], keys: List[str]) -> str:
    for key in keys:
        v = _gget(row, key)
        if v is not None and _as_str(v) != "":
            return _as_str(v)
    return ""


def _connect_db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(QR_DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(QR_DB_PATH, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row

    # journal_mode is persistent per database.  Repeating it for every QR
    # read can block behind the main sync writer, even though this endpoint is
    # otherwise a tiny SELECT.  The startup _init_db() call establishes it.
    global _qr_wal_ready
    if not _qr_wal_ready:
        with _qr_wal_lock:
            if not _qr_wal_ready:
                con.execute("PRAGMA journal_mode=WAL")
                _qr_wal_ready = True
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA foreign_keys=ON")

    return con


# ---------------------------------------------------------------------------
# PERFORMANCE FIX: schema initialization used to run on EVERY call to
# _init_db() — which every read function (_get_seed, _list_seeds) called
# before doing a plain SELECT. _init_db() opened "BEGIN IMMEDIATE", i.e. it
# grabbed a SQLite WRITE lock just to run "CREATE TABLE IF NOT EXISTS",
# meaning a simple GET /api/qr-code-generator/list request could contend
# for the same write lock as an actual QR create/update/delete. Now the
# schema is created at most ONCE per process (guarded by a lock + ready
# flag); every call after that is a plain in-memory boolean check with no
# connection opened and no lock taken.
# ---------------------------------------------------------------------------
_qr_schema_ready = False
_qr_schema_lock = threading.Lock()
_qr_wal_ready = False
_qr_wal_lock = threading.Lock()


def _init_db() -> None:
    global _qr_schema_ready
    if _qr_schema_ready:
        return
    with _qr_schema_lock:
        if _qr_schema_ready:
            return
        con = _connect_db()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {QR_TABLE} (
                    batch TEXT PRIMARY KEY,
                    v_length TEXT,
                    v_width TEXT,
                    v_thickness TEXT,
                    v_pieces TEXT,
                    v_ext_grade TEXT,
                    customer_name TEXT,
                    generation_location TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Existing QR rows remain intact; add only the new optional column.
            con.execute(f"ALTER TABLE {QR_TABLE} ADD COLUMN IF NOT EXISTS customer_name TEXT")
            # Preserve historical QR records; their original location is unknown.
            con.execute(f"ALTER TABLE {QR_TABLE} ADD COLUMN IF NOT EXISTS generation_location TEXT")
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS qr_printer_settings (
                    profile TEXT PRIMARY KEY,
                    printer_ip TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # CTL-1 replacement: migrate only its previously saved old address.
            con.execute(
                "UPDATE qr_printer_settings SET printer_ip=?, updated_at=? "
                "WHERE profile=? AND printer_ip=?",
                ("172.17.33.177", _utc_now_iso(), "CTL-1", "172.17.33.67"),
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS qr_audit_logs (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    user_name TEXT,
                    action TEXT,
                    batch TEXT,
                    timestamp TEXT
                )
                """
            )
            # Each completed operation has an immutable event. Event timestamps
            # are real PostgreSQL TIMESTAMPTZ values (not the existing text audit timestamps).
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS qr_activity_events (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    batch TEXT NOT NULL,
                    location TEXT NOT NULL,
                    client_ip TEXT,
                    printer_ip TEXT,
                    event_type TEXT NOT NULL,
                    event_time TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    user_name TEXT,
                    dpi INTEGER,
                    label_copies INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_qr_activity_events_time_type "
                "ON qr_activity_events (event_time, event_type)"
            )
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        _qr_schema_ready = True


def _log_action(user_name: str, action: str, batch: str) -> None:
    con = _connect_db()
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO qr_audit_logs (user_name, action, batch, timestamp) VALUES (?, ?, ?, ?)",
            (user_name, action, batch, _utc_now_iso())
        )
        con.commit()
    except Exception as e:
        con.rollback()
        print(f"Failed to save audit log: {e}")
    finally:
        con.close()


def _log_qr_activity(
    event_type: str, batch: str, location: str, client_ip: str = "",
    printer_ip: str = "", user_name: str = "", dpi: Optional[int] = None,
    label_copies: int = 0,
) -> None:
    """Append one event; it never updates or deletes earlier QR activity."""
    _init_db()
    con = _connect_db()
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            """INSERT INTO qr_activity_events
               (batch, location, client_ip, printer_ip, event_type, user_name, dpi, label_copies)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (_as_str(batch), _as_str(location) or "UNKNOWN", _as_str(client_ip),
             _as_str(printer_ip), event_type, _as_str(user_name), dpi, label_copies),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _qr_ist_range(day_from, day_through):
    """Indexed half-open UTC range covering whole IST calendar days."""
    start = datetime.combine(day_from, datetime.min.time(), tzinfo=IST)
    end = datetime.combine(day_through + timedelta(days=1), datetime.min.time(), tzinfo=IST)
    return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()


def _qr_daily_summary() -> Dict[str, Any]:
    today = datetime.now(IST).date()
    begin, end = _qr_ist_range(today, today)
    totals = {
        "generated": {"CTL-1": 0, "CTL-3": 0, "EF": 0, "AC": 0, "UNKNOWN": 0, "total": 0},
        "printed": {"CTL-1": 0, "CTL-3": 0, "EF": 0, "AC": 0, "UNKNOWN": 0, "total": 0},
        "regenerated": {"CTL-1": 0, "CTL-3": 0, "EF": 0, "AC": 0, "UNKNOWN": 0, "total": 0},
    }
    _init_db()
    con = _connect_db()
    try:
        rows = con.execute(
            """SELECT event_type, location, COUNT(*) AS qty
               FROM qr_activity_events
               WHERE event_time >= CAST(? AS TIMESTAMPTZ)
                 AND event_time < CAST(? AS TIMESTAMPTZ)
                 AND event_type IN ('GENERATED', 'PRINT_SUBMITTED', 'REGENERATED')
               GROUP BY event_type, location""",
            (begin, end),
        ).fetchall()
        for row in rows:
            metric = {"GENERATED": "generated", "PRINT_SUBMITTED": "printed",
                      "REGENERATED": "regenerated"}[row["event_type"]]
            location = row["location"] if row["location"] in ("CTL-1", "CTL-3", "EF", "AC") else "UNKNOWN"
            qty = int(row["qty"])
            totals[metric][location] += qty
            totals[metric]["total"] += qty
    finally:
        con.close()
    return {"ok": True, "date": today.isoformat(), "timezone": "Asia/Kolkata", **totals}


def _qr_activity_trend(period: str, metric: str) -> Dict[str, Any]:
    days = {"today": 1, "7d": 7, "30d": 30}[period]
    event_type = {"generated": "GENERATED", "printed": "PRINT_SUBMITTED",
                  "regenerated": "REGENERATED"}[metric]
    today = datetime.now(IST).date()
    first = today - timedelta(days=days - 1)
    begin, end = _qr_ist_range(first, today)
    dates = [first + timedelta(days=i) for i in range(days)]
    by_date = {d.isoformat(): {"day": d.isoformat(), "CTL-1": 0, "CTL-3": 0, "EF": 0, "AC": 0,
                               "UNKNOWN": 0, "total": 0} for d in dates}
    _init_db()
    con = _connect_db()
    try:
        rows = con.execute(
            """SELECT CAST(event_time AT TIME ZONE 'Asia/Kolkata' AS DATE) AS day,
                      location, COUNT(*) AS qty
               FROM qr_activity_events
               WHERE event_time >= CAST(? AS TIMESTAMPTZ)
                 AND event_time < CAST(? AS TIMESTAMPTZ)
                 AND event_type = ?
               GROUP BY CAST(event_time AT TIME ZONE 'Asia/Kolkata' AS DATE), location
               ORDER BY day ASC""",
            (begin, end, event_type),
        ).fetchall()
        for row in rows:
            day_value = row["day"]
            day_key = day_value.isoformat() if hasattr(day_value, "isoformat") else str(day_value)
            if day_key not in by_date:
                continue
            location = row["location"] if row["location"] in ("CTL-1", "CTL-3", "EF", "AC") else "UNKNOWN"
            qty = int(row["qty"])
            by_date[day_key][location] += qty
            by_date[day_key]["total"] += qty
    finally:
        con.close()
    rows = list(by_date.values())
    return {"ok": True, "period": period, "metric": metric, "timezone": "Asia/Kolkata",
            "dates": rows, "totals": {key: sum(day[key] for day in rows)
                                     for key in ("CTL-1", "CTL-3", "EF", "AC", "UNKNOWN", "total")}}


def _upsert_seed(payload: Dict[str, Any]) -> None:
    _init_db()
    batch = _as_str(payload.get("batch"))
    if not batch:
        raise ValueError("Batch is required")
    pieces = _as_str(payload.get("v_pieces"))
    if not pieces:
        raise ValueError("Pieces is required")
    customer_name = _as_str(payload.get("customer_name"))
    now = _utc_now_iso()
    con = _connect_db()
    try:
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(f"SELECT batch FROM {QR_TABLE} WHERE batch=?", (batch,)).fetchone()
        location = _qr_activity_location()
        # Do not mistake a regenerated existing batch for a newly created QR.
        event_type = ("GENERATED" if not existing else
                      "EDITED" if _as_str(payload.get("action_type")) == "edited"
                      else "REGENERATED")
        con.execute(
            f"""
            INSERT INTO {QR_TABLE} (
                batch, v_length, v_width, v_thickness, v_pieces, v_ext_grade,
                customer_name, generation_location, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(batch) DO UPDATE SET
                v_length=excluded.v_length,
                v_width=excluded.v_width,
                v_thickness=excluded.v_thickness,
                v_pieces=excluded.v_pieces,
                v_ext_grade=excluded.v_ext_grade,
                customer_name=excluded.customer_name,
                updated_at=excluded.updated_at
            """,
            (
                batch,
                _as_str(payload.get("v_length")),
                _as_str(payload.get("v_width")),
                _as_str(payload.get("v_thickness")),
                pieces,
                _as_str(payload.get("grade")),
                customer_name,
                location,
                now,
                now,
            ),
        )
        # Both the QR record and its activity must succeed/fail together.
        con.execute(
            """INSERT INTO qr_activity_events
               (batch, location, client_ip, printer_ip, event_type, user_name, dpi, label_copies)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (batch, location, _client_ip(), "", event_type,
             _as_str(payload.get("user_name")), None, 0),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _delete_seed(batch: str) -> None:
    _init_db()
    con = _connect_db()
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(f"DELETE FROM {QR_TABLE} WHERE batch=?", (_as_str(batch),))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _get_seed(batch: str) -> Dict[str, str]:
    _init_db()
    con = _connect_db()
    try:
        cur = con.execute(
            f"""
            SELECT batch, v_length, v_width, v_thickness, v_pieces, v_ext_grade, customer_name,
                   generation_location, created_at, updated_at
            FROM {QR_TABLE} WHERE batch=?
            """,
            (_as_str(batch),),
        )
        row = cur.fetchone()
        if not row:
            return {}
        return {
            "Batch":      _as_str(row["batch"]),
            "V_LENGTH":   _as_str(row["v_length"]),
            "V_WIDTH":    _as_str(row["v_width"]),
            "V_THICKNESS":_as_str(row["v_thickness"]),
            "V_PIECES":   _as_str(row["v_pieces"]),
            "V_EXT_GRADE":_as_str(row["v_ext_grade"]),
            "CustomerName": _as_str(row["customer_name"]),
            "GenerationLocation": _as_str(row["generation_location"]),
            "created_at": _as_str(row["created_at"]),
            "updated_at": _as_str(row["updated_at"]),
        }
    finally:
        con.close()


def _list_seeds(search: str = "", page: int = 1, page_size: int = 50) -> Dict[str, Any]:
    """Return one page of QR records; preserve the original sorting and search."""
    _init_db()
    s = _as_str(search)
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    con = _connect_db()
    try:
        where_sql = " WHERE LOWER(batch) LIKE ?" if s else ""
        params = (f"%{s.lower()}%",) if s else ()
        count = con.execute(
            f"SELECT COUNT(*) AS qty FROM {QR_TABLE}{where_sql}", params
        ).fetchone()
        total = int(count["qty"] or 0)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        cur = con.execute(
            f"""SELECT batch, v_length, v_width, v_thickness, v_pieces,
                       v_ext_grade, customer_name, generation_location,
                       created_at, updated_at
                FROM {QR_TABLE}{where_sql}
                ORDER BY updated_at DESC, batch ASC
                LIMIT ? OFFSET ?""",
            params + (page_size, (page - 1) * page_size),
        )
        rows = []
        for r in cur.fetchall():
            rows.append({
                "batch": _as_str(r["batch"]),
                "v_length": _as_str(r["v_length"]),
                "v_width": _as_str(r["v_width"]),
                "v_thickness": _as_str(r["v_thickness"]),
                "pieces": _as_str(r["v_pieces"]),
                "grade": _as_str(r["v_ext_grade"]),
                "customer_name": _as_str(r["customer_name"]),
                "generation_location": _as_str(r["generation_location"]),
                "created_at": _as_str(r["created_at"]),
                "updated_at": _as_str(r["updated_at"]),
            })
        return {"rows": rows, "page": page, "page_size": page_size,
                "total": total, "pages": pages}
    finally:
        con.close()


def _fetch_sheet_rows() -> List[Dict[str, str]]:
    rows = yard_google_sheets.fetch_sheet_rows()
    return [{k: (v if v is not None else "") for k, v in row.items()} for row in rows]


# Share one Google snapshot pass between batch lookup and customer dropdown.
# The shared data source and its existing refresh rules remain unchanged.
_qr_source_index_cache: Dict[str, Any] = {"version": None, "ready": False,
                                           "index": {}, "catalog": {}}
_qr_source_index_lock = threading.Lock()


def _get_qr_source_indexes() -> Dict[str, Any]:
    version = yard_google_sheets.get_source_version()
    cache = _qr_source_index_cache
    if cache["ready"] and cache["version"] == version:
        return cache
    with _qr_source_index_lock:
        if cache["ready"] and cache["version"] == version:
            return cache
        index: Dict[str, Dict[str, str]] = {}
        names: Dict[str, str] = {}
        additional_names: Dict[str, str] = {}
        batches: Dict[str, set] = {}
        customer_aliases = _field_aliases("CustomerName")
        for row in _fetch_sheet_rows():
            batch = _pick_any(row, ["Batch", "PK_Mat_batch", "PK Mat Batch"]).casefold()
            # First matching row is used for batch details, as before.
            if batch and batch not in index:
                index[batch] = row
            # Include both party-name columns in the selectable catalog.
            # Keep the existing per-batch suggestion and confirmation rules.
            for field in ("Sold to party Name", "Ship to party Name"):
                party_name = " ".join(_pick_any(row, [field]).split())
                if party_name:
                    additional_names.setdefault(party_name.casefold(), party_name)
            name = " ".join(_pick_any(row, customer_aliases).split())
            if not name:
                continue
            key = name.casefold()
            names.setdefault(key, name)
            if batch:
                batches.setdefault(batch, set()).add(key)
        # Preserve the original spelling of every existing catalog/suggestion name.
        for key, name in additional_names.items():
            names.setdefault(key, name)
        catalog = {
            "version": version, "ready": True,
            "names": sorted(names.values(), key=str.casefold),
            "batches": {b: sorted((names[n] for n in refs), key=str.casefold)
                        for b, refs in batches.items()},
        }
        cache.update({"version": version, "ready": True,
                      "index": index, "catalog": catalog})
        return cache


def _get_sheet_batch_index() -> Dict[str, Dict[str, str]]:
    return _get_qr_source_indexes()["index"]


def _find_sheet_row(batch: str) -> Dict[str, str]:
    target = _as_str(batch).casefold()
    return _get_sheet_batch_index().get(target, {}) if target else {}


def _get_customer_catalog() -> Dict[str, Any]:
    return _get_qr_source_indexes()["catalog"]


def _customer_candidates(batch: str) -> List[str]:
    return _get_customer_catalog()["batches"].get(_as_str(batch).casefold(), [])


def _batch_form_details(batch: str) -> Dict[str, Any]:
    """Read-only suggestions; preserve saved customer and bundle pieces."""
    row = _find_sheet_row(batch)
    seed = _get_seed(batch)
    candidates = _customer_candidates(batch)
    fields = {}
    for key, field in (("v_length", "V_LENGTH"), ("v_width", "V_WIDTH"),
                       ("v_thickness", "V_THICKNESS"), ("grade", "V_EXT_GRADE"),
                       ("v_pieces", "V_PIECES")):
        fields[key] = _pick_any(row, _field_aliases(field)) or _as_str(seed.get(field))
    if _as_str(seed.get("V_PIECES")):
        fields["v_pieces"] = _as_str(seed["V_PIECES"])
    fields["customer_name"] = _as_str(seed.get("CustomerName")) or (candidates[0] if len(candidates) == 1 else "")
    fields["ship_to_party_name"] = _pick_any(row, [
        "Ship to party Name", "Ship-to party Name", "ShipToPartyName"])
    fields["sold_to_party_name"] = _pick_any(row, [
        "Sold to party Name", "Sold-to party Name", "SoldToPartyName"])
    fields["ship_to_party_city"] = _pick_any(row, [
        "Ship to party City", "Ship-to party City", "ShipToPartyCity"])
    return {"fields": fields, "found": bool(row or seed), "customers": candidates,
            "allow_manual_customer": not candidates and not _as_str(seed.get("CustomerName"))}


def _combine_record(batch: str, current_base_url: str = "") -> Dict[str, Any]:
    current_base_url = (_as_str(current_base_url) or _request_base_url()).rstrip("/")
    if not current_base_url:
        current_base_url = QR_PUBLIC_BASE_URL

    seed      = _get_seed(batch)
    sheet_row = _find_sheet_row(batch)

    merged: Dict[str, Any] = {}
    for field in DISPLAY_FIELDS:
        val = _pick_any(sheet_row, _field_aliases(field)) if sheet_row else ""
        if not val and field in seed:
            val = seed.get(field, "")
        merged[field] = val

    if not merged.get("Batch"):
        merged["Batch"] = seed.get("Batch", _as_str(batch))

    for k in SEED_FIELDS:
        if not merged.get(k):
            merged[k] = seed.get(k, "")

    # Pieces are explicitly entered/confirmed at QR generation. Keep the
    # saved bundle quantity on its printed label even if the Google row shows
    # a different total quantity for the underlying material batch.
    if _as_str(seed.get("V_PIECES")):
        merged["V_PIECES"] = _as_str(seed["V_PIECES"])

    # The customer manually confirmed at QR generation must remain stable
    # after a future Google Sheet refresh or material dispatch.
    merged["CustomerName"] = (
        _as_str(seed.get("CustomerName"))
        or _pick_any(sheet_row, _field_aliases("CustomerName"))
    )
    # Keep the two source parties distinct from the operator-selected customer.
    merged["ShipToPartyName"] = _pick_any(sheet_row, [
        "Ship to party Name", "Ship-to party Name", "ShipToPartyName"])
    merged["SoldToPartyName"] = _pick_any(sheet_row, [
        "Sold to party Name", "Sold-to party Name", "SoldToPartyName"])
    merged["ShipToPartyCity"] = _pick_any(sheet_row, [
        "Ship to party City", "Ship-to party City", "ShipToPartyCity"])
    # Original generation location, NOT the current printer or reprint PC.
    merged["GenerationLocation"] = _as_str(seed.get("GenerationLocation"))

    batch_final = merged.get("Batch") or _as_str(batch)
    slug = _safe_slug(batch_final)

    merged["__meta"] = {
        "batch":                    batch_final,
        "seed_found":               bool(seed),
        "sheet_found":              bool(sheet_row),
        "current_base_url":         current_base_url,
        "public_base_url":          QR_PUBLIC_BASE_URL,
        "local_base_url":           QR_LOCAL_BASE_URL,
        "current_detail_url":       f"{current_base_url}/qr/batch/{slug}",
        "public_detail_url":        f"{QR_PUBLIC_BASE_URL}/qr/batch/{slug}",
        "local_detail_url":         f"{QR_LOCAL_BASE_URL}/qr/batch/{slug}",
        "current_public_image_url": f"{current_base_url}/qr/batch/{slug}/image.png",
        "current_local_image_url":  f"{current_base_url}/qr/batch/{slug}/image.png",
        "public_image_url":         f"{QR_PUBLIC_BASE_URL}/qr/batch/{slug}/image.png",
        "local_image_url":          f"{QR_LOCAL_BASE_URL}/qr/batch/{slug}/image.png",
        "current_print_url":        f"{current_base_url}/qr/batch/{slug}/print",
        "public_print_url":         f"{QR_PUBLIC_BASE_URL}/qr/batch/{slug}/print",
        "local_print_url":          f"{QR_LOCAL_BASE_URL}/qr/batch/{slug}/print",
        "update_bin_url":           UPDATE_BINNO_URL,
        "created_at":               seed.get("created_at", ""),
        "updated_at":               seed.get("updated_at", ""),
        "current_is_local":         _is_local_request(current_base_url),
        "client_ip":                _client_ip(),
        "selected_printer_ip":      _selected_printer_ip(),
    }
    return merged


def _font(size: int, bold: bool = False):
    candidates = []
    if bold:
        candidates.extend([
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
        ])
    else:
        candidates.extend([
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/calibri.ttf",
        ])
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _load_logo_image() -> Optional["Image.Image"]:
    if Image is None:
        return None
    try:
        if os.path.exists(QR_LOGO_PATH):
            return Image.open(QR_LOGO_PATH).convert("RGBA")
    except Exception:
        pass
    return None


def _draw_wrapped_center(draw, text: str, box, font, fill="#111111", line_gap: int = 4):
    x1, y1, x2, y2 = box
    max_w = x2 - x1
    words = text.split()
    lines: List[str] = []
    current = ""
    for word in words:
        probe = word if not current else current + " " + word
        bbox = draw.textbbox((0, 0), probe, font=font)
        if bbox[2] - bbox[0] <= max_w:
            current = probe
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    if not lines:
        lines = [text]

    line_heights = []
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        line_heights.append(bbox[3] - bbox[1])

    total_h = sum(line_heights) + line_gap * max(0, len(lines) - 1)
    y = y1 + max(0, (y2 - y1 - total_h) // 2)

    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        x = x1 + max(0, (max_w - tw) // 2)
        draw.text((x, y), line, font=font, fill=fill)
        y += th + line_gap


def _physical_text(record: Dict[str, Any], field: str, unit: str = "") -> str:
    value = _as_str(record.get(field)) or "-"
    if unit and value != "-" and not value.lower().endswith(unit.lower()):
        value += f" {unit}"
    return value


def _fit_text(draw, label: str, max_width: int, start_px: int, min_px: int, bold: bool = True):
    for font_px in range(start_px, min_px - 1, -2):
        font = _font(font_px, bold=bold)
        if draw.textbbox((0, 0), label, font=font)[2] <= max_width:
            return font
    return _font(min_px, bold=bold)


def _wrap_label_text(draw, label: str, max_width: int, font, max_lines: int = 2) -> List[str]:
    label = " ".join(label.split()) or "-"
    lines: List[str] = []
    current = ""
    for word in label.split():
        trial = (current + " " + word).strip()
        if draw.textbbox((0, 0), trial, font=font)[2] <= max_width:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    # Avoid printing cropped/inaccurate names; font will shrink to fit below.
    return lines


def _label_qr_url(batch: str) -> str:
    # URL quoting leaves tildes intact. Escape them for the native ZPL payload.
    slug = _safe_slug(batch).replace("~", "%7E")
    return f"{QR_LABEL_BASE_URL}/qr/batch/{slug}"


def _build_single_label(record: Dict[str, Any], qr_url: str,
                        render_dpi: int = PRINTER_DPI) -> "Image.Image":
    """Render the approved Option C layout on one 100 × 75 mm label."""
    W = round(LABEL_W_MM / 25.4 * render_dpi)
    H = round(LABEL_H_MM / 25.4 * render_dpi)
    canvas = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(canvas)

    def x(value: float) -> int:
        return round(value * W / 1200)

    def y(value: float) -> int:
        return round(value * H / 900)

    def box(left, top, right, bottom):
        return (x(left), y(top), x(right), y(bottom))

    def fitted(left, top, right, bottom, value, max_size, max_lines=1, centered=False):
        # Fit the full text, using extra lines for long batch IDs, cities or names.
        width = x(right) - x(left)
        height = y(bottom) - y(top)
        gap = max(1, y(5))
        min_size = min(y(max_size), max(5, y(16)))
        for size in range(y(max_size), min_size - 1, -1):
            font = _font(size, bold=True)
            lines = (value,) if max_lines == 1 else _wrap_label_text(draw, value, width, font)
            bounds = [draw.textbbox((0, 0), line, font=font) for line in lines]
            ink_heights = [b[3] - b[1] for b in bounds]
            if (len(lines) <= max_lines
                    and all(b[2] - b[0] <= width for b in bounds)
                    and sum(ink_heights) + (len(lines) - 1) * gap <= height):
                break
        else:
            raise ValueError(f"Label text is too long to fit without clipping: {value}")
        next_y = y(top)
        for line, bounds, ink_height in zip(lines, bounds, ink_heights):
            left_px = x(left)
            if centered:
                left_px += (width - (bounds[2] - bounds[0])) // 2
            draw.text((left_px - bounds[0], next_y - bounds[1]), line, font=font, fill="black")
            next_y += ink_height + gap

    draw.rectangle(box(10, 10, 1190, 890), outline="black", width=max(1, x(3)))
    fitted(30, 24, 850, 58, "JINDAL STEEL", 30)
    location = record.get("GenerationLocation")
    title = "PLATE MILL | " + (location if location in ("EF", "AC") else "CTL")
    fitted(890, 29, 1170, 58, title, 25)
    draw.line(box(30, 65, 1170, 65), fill="black", width=max(1, x(2)))

    # Whole-dot modules keep the QR edges sharp at every supported resolution.
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=1, border=4)
    qr.add_data(qr_url)
    qr.make(fit=True)
    modules = qr.modules_count + 8
    module_size = min(x(410) // modules, y(410) // modules)
    if module_size < 1:
        raise ValueError("QR URL is too long to fit on the label.")
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    resample = Image.Resampling.NEAREST if hasattr(Image, "Resampling") else Image.NEAREST
    qr_size = modules * module_size
    canvas.paste(img.resize((qr_size, qr_size), resample), (x(35), y(70)))

    fitted(495, 141, 1170, 184, "BATCH ID", 36)
    fitted(495, 195, 1170, 307, _as_str(record.get("Batch")) or "-", 87, max_lines=3)
    fitted(495, 321, 1170, 363, "SHIP TO PARTY CITY", 33)
    fitted(495, 373, 1170, 486, _as_str(record.get("ShipToPartyCity")) or "Not available", 61, max_lines=3)
    for top, heading, key in (
        (506, "SHIP TO PARTY NAME", "ShipToPartyName"),
        (624, "SOLD TO PARTY NAME", "SoldToPartyName"),
    ):
        fitted(30, top, 1170, top + 32, heading, 27)
        fitted(30, top + 35, 1170, top + 111, _as_str(record.get(key)) or "Not available",
               63, max_lines=3)

    dims = [
        ("THICKNESS", _physical_text(record, "V_THICKNESS", "mm")),
        ("WIDTH", _physical_text(record, "V_WIDTH", "mm")),
        ("LENGTH", _physical_text(record, "V_LENGTH", "mm")),
        ("PIECES", _physical_text(record, "V_PIECES")),
    ]
    for i, (heading, value) in enumerate(dims):
        left = 30 + i * 286
        draw.rectangle(box(left, 778, left + 280, 850), outline="black", width=max(1, x(1)))
        fitted(left + 8, 785, left + 272, 807, heading, 19)
        fitted(left + 8, 811, left + 272, 843, value, 34)

    fitted(30, 857, 1170, 873, "DO NOT REMOVE/TAMPER THIS LABEL", 16, centered=True)
    fitted(30, 875, 1170, 887, "Generated from Yard Management Software", 10, centered=True)
    return canvas


def _build_combined_label(batch: str, preview: bool = False) -> bytes:
    if qrcode is None or Image is None or ImageDraw is None or ImageFont is None:
        raise RuntimeError("Missing required libraries: qrcode and pillow")

    record = _combine_record(batch, current_base_url=_request_base_url())
    batch_text = _as_str(record.get("Batch")) or _as_str(batch)

    render_dpi = 203 if preview else PRINTER_DPI
    single = _build_single_label(record, _label_qr_url(batch_text), render_dpi=render_dpi)
    width = round(LABEL_W_MM / 25.4 * render_dpi)
    label_height = round(LABEL_H_MM / 25.4 * render_dpi)
    page_height = round(PAGE_H_MM / 25.4 * render_dpi)
    combined = Image.new("RGB", (width, page_height), "white")
    combined.paste(single, (0, 0))
    combined.paste(single, (0, label_height))
    out = io.BytesIO()
    combined.save(out, format="PNG", dpi=(render_dpi, render_dpi))
    return out.getvalue()


# ── FINAL CLEAN ROUTING ────────────────────────────────────────────────────────
def _zpl_safe(value: Any) -> str:
    # Treat all source material strings as data, never as ZPL commands.
    clean = unicodedata.normalize("NFKD", _as_str(value))
    clean = clean.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[\^~\x00-\x1f]", " ", clean).strip() or "-"


def _zpl_single_label(record: Dict[str, Any], qr_url: str, dpi: int, offset: int) -> str:
    """Produce the Option C layout using the printer's native QR and text."""
    import textwrap

    width = 800 if dpi == 203 else (1181 if dpi == 300 else 2362)
    height = 600 if dpi == 203 else (886 if dpi == 300 else 1772)

    def x(value: float) -> int:
        return round(value * width / 1200)

    def y(value: float) -> int:
        return round(value * height / 900)

    def pos(left, top):
        return f"^FO{x(left)},{offset + y(top)}"

    z = []

    def rectangle(left, top, right, bottom, thickness=1):
        z.append(pos(left, top) + f"^GB{x(right) - x(left)},{max(1, y(bottom) - y(top))},"
                 f"{max(1, x(thickness))}^FS")

    def fitted(left, top, right, bottom, value, max_size, max_lines=1, centered=False):
        value = _zpl_safe(value)
        available_width = x(right) - x(left)
        available_height = y(bottom) - y(top)
        gap = max(1, y(5))
        max_height = min(y(max_size), available_height)
        min_height = min(max_height, max(5, y(16)))
        for font_height in range(max_height, min_height - 1, -1):
            # Budget a full character width plus one dot for rounding and spacing.
            font_width = max(3, round(font_height * 0.72))
            columns = max(1, (available_width - 2) // (font_width + 1))
            lines = [value] if max_lines == 1 else textwrap.wrap(
                value, width=columns, break_long_words=True, break_on_hyphens=False)
            if (len(lines) <= max_lines and all(len(line) <= columns for line in lines)
                    and len(lines) * font_height + (len(lines) - 1) * gap <= available_height):
                break
        else:
            raise ValueError(f"Label text is too long to fit without clipping: {value}")

        for i, line in enumerate(lines):
            row = offset + y(top) + i * (font_height + gap)
            align = f"^FB{available_width},1,0,C" if centered else ""
            z.append(f"^FO{x(left)},{row}{align}^A0N,{font_height},{font_width}^FD{line}^FS")

    rectangle(10, 10, 1190, 890, 3)
    fitted(30, 24, 850, 58, "JINDAL STEEL", 30)
    fitted(890, 29, 1170, 58, "PLATE MILL | CTL", 25)
    rectangle(30, 65, 1170, 67, 2)

    if qrcode is None:
        raise RuntimeError("Missing required library: qrcode")
    # LA uses correction level L and automatic input. Size against a single
    # byte segment, leaving four modules clear and room for EF/AC alignment.
    probe = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=1, border=4)
    probe.add_data(qr_url, optimize=0)
    probe.make(fit=True)
    modules = probe.modules_count + 8
    margin_scale = 0.94
    mag = int(min(x(410), y(410)) * margin_scale) // modules
    if mag < 1:
        raise ValueError("QR URL is too long to fit on the label.")
    # EF/AC scales field origins, but the printer's QR modules are whole dots.
    quiet_x = x(35) + (4 * mag + 1) / margin_scale
    quiet_y = y(70) + (4 * mag + 1) / margin_scale
    z.append(f"^FO{round(quiet_x)},{offset + round(quiet_y)}^BQN,2,{mag}^FDLA,{qr_url}^FS")

    fitted(495, 141, 1170, 184, "BATCH ID", 36)
    fitted(495, 195, 1170, 307, record.get("Batch"), 87, max_lines=3)
    fitted(495, 321, 1170, 363, "SHIP TO PARTY CITY", 33)
    fitted(495, 373, 1170, 486, record.get("ShipToPartyCity") or "Not available", 61, max_lines=3)
    for top, heading, key in (
        (506, "SHIP TO PARTY NAME", "ShipToPartyName"),
        (624, "SOLD TO PARTY NAME", "SoldToPartyName"),
    ):
        fitted(30, top, 1170, top + 32, heading, 27)
        fitted(30, top + 35, 1170, top + 111, record.get(key) or "Not available", 63, max_lines=3)

    dims = [
        ("THICKNESS", _physical_text(record, "V_THICKNESS", "mm")),
        ("WIDTH", _physical_text(record, "V_WIDTH", "mm")),
        ("LENGTH", _physical_text(record, "V_LENGTH", "mm")),
        ("PIECES", _physical_text(record, "V_PIECES")),
    ]
    for i, (heading, value) in enumerate(dims):
        left = 30 + i * 286
        rectangle(left, 778, left + 280, 850)
        fitted(left + 8, 785, left + 272, 807, heading, 19)
        fitted(left + 8, 811, left + 272, 843, value, 34)

    fitted(30, 857, 1170, 873, "DO NOT REMOVE/TAMPER THIS LABEL", 16, centered=True)
    fitted(30, 875, 1170, 887, "Generated from Yard Management Software", 10, centered=True)
    return "\n".join(z)


def _build_printer_zpl(record: Dict[str, Any], qr_url: str, dpi: int) -> str:
    if dpi not in (203, 300, 600):
        raise ValueError("Unsupported printer DPI")
    width = 800 if dpi == 203 else (1181 if dpi == 300 else 2362)
    length = 1200 if dpi == 203 else (1772 if dpi == 300 else 3543)
    second_offset = 600 if dpi == 203 else (886 if dpi == 300 else 1772)
    return (f"^XA\n^PW{width}\n^LL{length}\n^LH0,0\n"
            + _zpl_single_label(record, qr_url, dpi, 0) + "\n"
            + _zpl_single_label(record, qr_url, dpi, second_offset)
            + "\n^XZ\n")


def _build_ef_printer_zpl(record: Dict[str, Any], qr_url: str) -> str:
    """EF-only 300-DPI alignment, with a 2 mm minimum inset per copy."""
    dpi = 300
    width = round(100 / 25.4 * dpi)
    length = round(150 / 25.4 * dpi)
    copy_height = round(75 / 25.4 * dpi)
    margin = round(2 / 25.4 * dpi)
    # Fit the existing design inside each copy, without changing its contents.
    scale = min((width - 2 * margin) / width,
                (copy_height - 2 * margin) / copy_height)
    x_inset = round((width - width * scale) / 2)
    y_inset = round((copy_height - copy_height * scale) / 2)

    def scaled(value: str) -> int:
        return max(1, round(int(value) * scale))

    def label(offset: int) -> str:
        lines = []
        for line in _zpl_single_label(record, qr_url, dpi, 0).splitlines():
            # Transform commands only, never batch/customer text or QR URLs.
            commands, marker, data = line.partition("^FD")
            commands = re.sub(r"\^FO(\d+),(\d+)",
                lambda m: f"^FO{x_inset + round(int(m[1]) * scale)},{offset + y_inset + round(int(m[2]) * scale)}", commands)
            commands = re.sub(r"\^GB(\d+),(\d+),(\d+)",
                lambda m: f"^GB{scaled(m[1])},{scaled(m[2])},{scaled(m[3])}", commands)
            commands = re.sub(r"\^A0N,(\d+),(\d+)",
                lambda m: f"^A0N,{scaled(m[1])},{scaled(m[2])}", commands)
            commands = re.sub(r"\^FB(\d+)",
                lambda m: f"^FB{scaled(m[1])}", commands)
            if marker and data == "PLATE MILL | CTL^FS":
                data = "PLATE MILL | EF^FS"
            # Keep native QR modules at their calculated whole-dot size.
            lines.append(commands + marker + data)
        return "\n".join(lines)

    # Reset inherited label shift/top offsets for EF; do not save printer NVRAM.
    return (f"^XA\n^PW{width}\n^LL{length}\n^LS0\n^LT0\n^LH0,0\n"
            + label(0) + "\n" + label(copy_height) + "\n^XZ\n")


def register_qr_code_generator(app):
    _init_db()

    @app.get("/qr-code-generator")
    def qr_code_generator_page():
        return render_template(
            "qr_code_generator.html",
            page_mode="generator",
            qr_public_base_url=QR_PUBLIC_BASE_URL,
            qr_local_base_url=QR_LOCAL_BASE_URL,
            current_base_url=_request_base_url(),
            update_bin_url=UPDATE_BINNO_URL,
        )

    @app.get("/api/qr-code-generator/customers")
    def api_qr_customers():
        try:
            catalog = _get_customer_catalog()
            return jsonify({"ok": True, "customers": catalog["names"],
                            "source_version": str(catalog["version"] or "")})
        except Exception as exc:
            LOG.exception("QR customer list failed")
            return jsonify({"ok": False, "error": str(exc)}), 503

    @app.get("/api/qr-code-generator/batch-customers")
    def api_qr_batch_customers():
        batch = _as_str(request.args.get("batch"))
        try:
            return jsonify({"ok": True, "batch": batch,
                            **(_batch_form_details(batch) if batch else {"customers": [], "fields": {}, "found": False, "allow_manual_customer": False})})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 503

    @app.get("/api/qr-code-generator/printers")
    def api_qr_printer_settings():
        return jsonify({"ok": True, "printers": _effective_printer_settings(),
                        "current_client_ip": _client_ip(),
                        "active_profile": _printer_profile_for_client(),
                        "matched_client": _client_ip() in {p["client_ip"] for p in PRINTER_PROFILES.values()},
                        "selected_printer_ip": _selected_printer_ip(),
                        "can_edit": _settings_editor_allowed(),
                        "pin_required": bool(QR_PRINTER_SETTINGS_PIN)})

    @app.post("/api/qr-code-generator/printers")
    def api_qr_save_printer_settings():
        if not _settings_editor_allowed():
            return jsonify({"ok": False, "error": "Printer settings can only be modified from the plant LAN or by a logged-in administrator."}), 403
        if request.headers.get("Origin") and request.headers["Origin"].rstrip("/") != request.host_url.rstrip("/"):
            return jsonify({"ok": False, "error": "Invalid request origin."}), 403
        body = request.get_json(silent=True) or {}
        if QR_PRINTER_SETTINGS_PIN and not hmac.compare_digest(_as_str(body.get("pin")), QR_PRINTER_SETTINGS_PIN):
            return jsonify({"ok": False, "error": "Incorrect printer-settings PIN."}), 403
        try:
            requested = body.get("printers") or {}
            if "AC" not in requested:
                requested["AC"] = _saved_printer_ips().get("AC", "")
            settings = {profile: ("" if profile == "AC" and not _as_str(requested.get(profile, ""))
                                  else _valid_printer_ip(requested.get(profile, "")))
                        for profile in ("CTL-3", "CTL-1", "EF", "AC")}
            _save_printer_settings(settings)
            _log_action(_as_str(body.get("user_name")) or "Unknown User",
                        "updated_printer_ips", "CTL-3 / CTL-1 / EF / AC")
            return jsonify({"ok": True, "printers": _effective_printer_settings()})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            LOG.exception("QR printer settings update failed")
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.post("/api/qr-code-generator/generate")
    def api_qr_code_generate():
        payload   = request.get_json(silent=True) or request.form.to_dict() or {}
        batch     = _as_str(payload.get("batch"))
        user_name = _as_str(payload.get("user_name", "Unknown User"))
        action_type = _as_str(payload.get("action_type", "generated"))

        if not batch:
            return jsonify({"ok": False, "error": "Batch is required."}), 400

        try:
            details = _batch_form_details(batch)
            for key, value in details["fields"].items():
                if not _as_str(payload.get(key)):
                    payload[key] = value
        except Exception:
            LOG.exception("QR batch autofill failed")
            return jsonify({"ok": False, "error": "Could not look up batch details. Please retry."}), 503
        for key, label in (("v_width", "Width"), ("v_thickness", "Thickness"), ("grade", "Grade")):
            if not _as_str(payload.get(key)):
                return jsonify({"ok": False, "error": f"{label} is unavailable for this batch. Please enter it."}), 400

        if not _as_str(payload.get("v_pieces")):
            sheet_row = _find_sheet_row(batch)
            if sheet_row:
                payload["v_pieces"] = _pick_any(sheet_row, ["V_PIECES", "Pieces", "V Pieces", "BATCH-V_PIECES"])
            if not _as_str(payload.get("v_pieces")):
                return jsonify({"ok": False, "error": "Pieces is required."}), 400

        # The stored customer remains authoritative for reprints; never
        # auto-replace it from a newly fetched Google snapshot.
        chosen = " ".join(_as_str(payload.get("customer_name")).split())
        if not chosen and (details["customers"] or
                           details["fields"].get("ship_to_party_name") or
                           details["fields"].get("sold_to_party_name")):
            return jsonify({"ok": False, "error": "Customer information exists for this batch. Please select the correct customer."}), 400
        if chosen:
            try:
                catalog = _get_customer_catalog()
                existing_customer = _as_str(_get_seed(batch).get("CustomerName"))
                catalog_map = {n.casefold(): n for n in catalog["names"]}
                if chosen.casefold() in catalog_map:
                    chosen = catalog_map[chosen.casefold()]
                elif not details["allow_manual_customer"] and (not existing_customer or chosen.casefold() != existing_customer.casefold()):
                    return jsonify({"ok": False, "error": "Select a customer from the current Google Sheet list."}), 400
                candidates = _customer_candidates(batch)
                if candidates and chosen.casefold() not in {n.casefold() for n in candidates}:
                    if not bool(payload.get("confirm_customer_mismatch")):
                        return jsonify({"ok": False, "requires_customer_confirmation": True,
                                        "google_customers": candidates,
                                        "error": "Selected customer differs from this Batch's Google Sheet customer."}), 409
                payload["customer_name"] = chosen
            except Exception as exc:
                LOG.exception("QR customer validation failed")
                return jsonify({"ok": False, "error": "Could not validate customer against the shared Google Sheet."}), 503
        else:
            payload["customer_name"] = ""

        try:
            _upsert_seed(payload)
            _log_action(user_name, action_type, batch)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

        rec = _combine_record(batch, current_base_url=_request_base_url())
        return jsonify({
            "ok":   True,
            "batch": rec["__meta"]["batch"],
            "record": rec,
            "current_detail_url":       rec["__meta"]["current_detail_url"],
            "public_detail_url":        rec["__meta"]["public_detail_url"],
            "local_detail_url":         rec["__meta"]["local_detail_url"],
            "current_public_image_url": rec["__meta"]["current_public_image_url"],
            "current_local_image_url":  rec["__meta"]["current_local_image_url"],
            "current_print_url":        rec["__meta"]["current_print_url"],
            "client_ip":                rec["__meta"]["client_ip"],
            "selected_printer_ip":      rec["__meta"]["selected_printer_ip"],
        })

    @app.get("/api/qr-code-generator/activity-summary")
    def api_qr_activity_summary():
        try:
            response = jsonify(_qr_daily_summary())
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception:
            LOG.exception("QR activity summary failed")
            return jsonify({"ok": False, "error": "Unable to load QR activity summary."}), 500

    @app.get("/api/qr-code-generator/activity-trend")
    def api_qr_activity_trend():
        period = _as_str(request.args.get("period")) or "7d"
        metric = _as_str(request.args.get("metric")) or "generated"
        if period not in ("today", "7d", "30d") or metric not in ("generated", "printed", "regenerated"):
            return jsonify({"ok": False, "error": "Unsupported trend period or metric."}), 400
        try:
            response = jsonify(_qr_activity_trend(period, metric))
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception:
            LOG.exception("QR activity trend failed")
            return jsonify({"ok": False, "error": "Unable to load QR activity trend."}), 500

    @app.get("/api/qr-code-generator/activity-trend.xlsx")
    def api_qr_activity_trend_excel():
        period = _as_str(request.args.get("period")) or "7d"
        metric = _as_str(request.args.get("metric")) or "generated"
        if period not in ("today", "7d", "30d") or metric not in ("generated", "printed", "regenerated"):
            return jsonify({"ok": False, "error": "Unsupported trend period or metric."}), 400
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            trend = _qr_activity_trend(period, metric)
            workbook = Workbook()
            ws = workbook.active
            ws.title = "QR Activity"
            ws.append(["JINDAL STEEL | QR ACTIVITY TREND"])
            ws.append(["Metric", metric.title(), "Period", period, "Timezone", "Asia/Kolkata"])
            ws.append([])
            ws.append(["Date (IST)", "CTL-1", "CTL-3", "EF", "AC", "Unknown", "Total"])
            for point in trend["dates"]:
                ws.append([point["day"], point["CTL-1"], point["CTL-3"], point["EF"], point["AC"],
                           point["UNKNOWN"], point["total"]])
            ws.append(["TOTAL", trend["totals"]["CTL-1"], trend["totals"]["CTL-3"], trend["totals"]["EF"], trend["totals"]["AC"],
                       trend["totals"]["UNKNOWN"], trend["totals"]["total"]])
            for cell in ws[4]:
                cell.fill = PatternFill("solid", fgColor="224B7A")
                cell.font = Font(color="FFFFFF", bold=True)
            for cell in ws[ws.max_row]:
                cell.font = Font(bold=True)
            for col, width in {"A": 19, "B": 16, "C": 16, "D": 16, "E": 16, "F": 16, "G": 16}.items():
                ws.column_dimensions[col].width = width
            ws.freeze_panes = "A5"
            for row in ws.iter_rows(min_row=5, min_col=2, max_col=7):
                for cell in row:
                    cell.alignment = Alignment(horizontal="center")
            stream = io.BytesIO()
            workbook.save(stream)
            stream.seek(0)
            response = send_file(stream, as_attachment=True,
                download_name=f"QR_{metric}_{period}_{datetime.now(IST):%Y%m%d}.xlsx",
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception:
            LOG.exception("QR activity trend Excel export failed")
            return jsonify({"ok": False, "error": "Unable to export QR activity."}), 500

    @app.get("/api/qr-code-generator/list")
    def api_qr_code_list():
        search = _as_str(request.args.get("search"))
        try:
            page = max(1, int(request.args.get("page", "1")))
            page_size = min(100, max(1, int(request.args.get("page_size", "50"))))
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "Invalid pagination parameters."}), 400
        result = _list_seeds(search, page, page_size)
        return jsonify({"ok": True, **result})

    @app.post("/api/qr-code-generator/delete")
    def api_qr_code_delete():
        payload   = request.get_json(silent=True) or request.form.to_dict() or {}
        batch     = _as_str(payload.get("batch"))
        user_name = _as_str(payload.get("user_name", "Unknown User"))
        if not batch:
            return jsonify({"ok": False, "error": "Batch is required."}), 400
        _delete_seed(batch)
        _log_action(user_name, "deleted", batch)
        return jsonify({"ok": True})

    @app.get("/api/qr-code-generator/history")
    def api_qr_code_history():
        con = _connect_db()
        try:
            cur = con.execute(
                "SELECT user_name, action, batch, timestamp FROM qr_audit_logs ORDER BY id DESC LIMIT 200"
            )
            rows = [dict(r) for r in cur.fetchall()]
            return jsonify({"ok": True, "history": rows})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)})
        finally:
            con.close()

    @app.get("/api/qr/batch/<path:batch>")
    def api_qr_batch_details(batch: str):
        rec = _combine_record(batch, current_base_url=_request_base_url())
        if not rec.get("Batch") and not rec["__meta"]["seed_found"] and not rec["__meta"]["sheet_found"]:
            return jsonify({"ok": False, "error": "Batch not found."}), 404
        return jsonify({"ok": True, "record": rec})

    @app.get("/qr/batch/<path:batch>")
    def qr_batch_detail_page(batch: str):
        record = _combine_record(batch, current_base_url=_request_base_url())
        if not record.get("Batch") and not record["__meta"]["seed_found"] and not record["__meta"]["sheet_found"]:
            return render_template(
                "qr_code_generator.html",
                page_mode="detail",
                qr_public_base_url=QR_PUBLIC_BASE_URL,
                qr_local_base_url=QR_LOCAL_BASE_URL,
                current_base_url=_request_base_url(),
                update_bin_url=UPDATE_BINNO_URL,
                record=None,
                requested_batch=batch,
                display_fields=DISPLAY_FIELDS,
            ), 404
        return render_template(
            "qr_code_generator.html",
            page_mode="detail",
            qr_public_base_url=QR_PUBLIC_BASE_URL,
            qr_local_base_url=QR_LOCAL_BASE_URL,
            current_base_url=_request_base_url(),
            update_bin_url=UPDATE_BINNO_URL,
            record=record,
            requested_batch=batch,
            display_fields=DISPLAY_FIELDS,
        )

    @app.get("/qr/batch/<path:batch>/image.png")
    def qr_batch_image(batch: str):
        try:
            # ?preview=1 is a lightweight display image; default remains 600 DPI.
            png = _build_combined_label(batch, preview=request.args.get("preview") == "1")
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500
        return send_file(
            io.BytesIO(png),
            mimetype="image/png",
            download_name=f"{_as_str(batch)}_label.png",
        )

    @app.get("/qr/batch/<path:batch>/print")
    def qr_batch_print_page(batch: str):
        record = _combine_record(batch, current_base_url=_request_base_url())
        if not record.get("Batch"):
            return "Batch not found", 404

        batch_text = _as_str(record.get("Batch"))
        qr_url = _label_qr_url(batch_text)

        # The resolution follows the CLIENT PC identity, not printer IP.
        # Changing CTL-1 or CTL-3 address will not swap 300/600 DPI formats.
        printer_ip = _selected_printer_ip()
        profile = _printer_profile_for_client()
        dpi = PRINTER_PROFILES[profile]["dpi"]
        if profile in ("EF", "AC"):
            zpl = _build_ef_printer_zpl(record, qr_url)
            if profile == "AC":
                zpl = zpl.replace("^FDPLATE MILL | EF^FS", "^FDPLATE MILL | AC^FS")
        else:
            zpl = _build_printer_zpl(record, qr_url, dpi)

        try:
            client_ip = _client_ip()
            printer_ip = _send_zpl_to_printer(zpl)
            try:
                _log_qr_activity("PRINT_SUBMITTED", batch_text,
                                 _qr_activity_location(client_ip), client_ip,
                                 printer_ip, "", dpi, 2)
            except Exception:
                LOG.exception("QR print succeeded but recording the activity failed")
                return (f"✅ Printed successfully from client {client_ip} on printer {printer_ip}. "
                        "⚠️ QR print tracking could not be recorded.")
            return f"✅ Printed successfully from client {client_ip} on printer {printer_ip}"
        except Exception as e:
            client_ip = _client_ip()
            printer_ip = _selected_printer_ip()
            try:
                _log_qr_activity("PRINT_FAILED", batch_text,
                                 _qr_activity_location(client_ip), client_ip,
                                 printer_ip, "", dpi, 0)
            except Exception:
                LOG.exception("Could not record failed QR print activity")
            return (
                f"❌ Print failed for client {client_ip} on printer {printer_ip}:{QR_PRINTER_PORT}. "
                f"{str(e)}"
            )
