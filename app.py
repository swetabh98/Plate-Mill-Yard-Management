# app.py
from __future__ import annotations
import os
import json
import uuid
import socket
import threading
import time
import logging
from flask import Flask, redirect, render_template, session, url_for, jsonify, request, g
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import QueuePool
from yard_pg_sql import rewrite_pg_statement
from werkzeug.middleware.proxy_fix import ProxyFix

# Import all our newly separated modules
from yard_utils import utc_now_iso_z, utc_today_str, pick_event_time, to_iso_utc_z, _ISO_FMT_Z
from yard_bins import (
    canon_bin, runtime_fix_type, BAY_CODES, 
    canon_bay, BIN_OK, BWP_BIN_WITH_SUFFIX, BWP_BIN_OK, CTL_BIN_OK
)
from yard_auth import register_auth_routes, get_user_db
from yard_actions import register_action_routes
from yard_api import register_api_routes

# New published Google Sheet CSV API used across Yard Management.
# Keeping this as an environment default prevents older modules from falling back
# to the retired /export?format=csv sheet URL.
NEW_GOOGLE_SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl"
    "/pub?output=csv"
)
os.environ.setdefault("YARD_SHEET_CSV_URL", NEW_GOOGLE_SHEET_CSV_URL)

from yard_google_sheets import register_google_sheets_sync, fetch_sheet_rows, get_source_version

from admin import register_admin_routes
from chatbot import register_chatbot_routes
from telemetry import register_telemetry_routes
from reports import register_reports_routes

# -----------------------------------------------------------------------------
# Flask Configuration
# -----------------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret")
app.config.update(
    SESSION_PERMANENT=True,
    SESSION_REFRESH_EACH_REQUEST=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE=os.getenv("SESSION_COOKIE_SAMESITE", "Lax"),
)

_TRUST_PROXY = (os.getenv("TRUST_PROXY_HEADERS") or "").strip().lower() in ("1", "true", "yes", "y", "on")
_FORCE_HTTPS = (os.getenv("FORCE_HTTPS") or "").strip().lower() in ("1", "true", "yes", "y", "on")

if _TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# -----------------------------------------------------------------------------
# DB Initialization
# -----------------------------------------------------------------------------
DB_PATH = os.getenv("YARD_DB_PATH", "yard_logic/yard_data.db")
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
if not DATABASE_URL.startswith("postgresql+psycopg://"):
    raise RuntimeError("Set PostgreSQL DATABASE_URL before starting Yard Management; SQLite fallback is disabled.")

_is_sqlite = DATABASE_URL.startswith("sqlite")
if _is_sqlite:
    # NullPool opens a brand-new SQLite connection for every small operation.
    # The old connect listener also re-ran ``PRAGMA journal_mode=WAL`` on every
    # one of those connections.  Changing journal mode requires SQLite locking
    # and made otherwise read-only requests wait behind a Google-sheet import.
    # Keep a bounded pool instead: connections retain their per-connection
    # timeout/synchronous settings and WAL is enabled once per database file.
    _sqlite_pool_size = max(2, int(os.getenv("SQLITE_POOL_SIZE", "8") or "8"))
    _sqlite_pool_overflow = max(0, int(os.getenv("SQLITE_POOL_MAX_OVERFLOW", "8") or "8"))
    engine = create_engine(
        DATABASE_URL,
        poolclass=QueuePool,
        pool_size=_sqlite_pool_size,
        max_overflow=_sqlite_pool_overflow,
        pool_timeout=float(os.getenv("SQLITE_POOL_TIMEOUT_SECONDS", "5") or "5"),
        connect_args={"check_same_thread": False, "timeout": 30.0},
        future=True,
    )
else:
    # Allow the configured HTTP workers and background refreshers to borrow
    # connections without all waiting on SQLAlchemy's implicit 5+10 default.
    # This does not change the Waitress thread count or any query/transaction.
    _pg_pool_size = max(2, int(os.getenv("YARD_PG_POOL_SIZE", os.getenv("WAITRESS_THREADS", "16")) or "16"))
    engine = create_engine(
        DATABASE_URL,
        poolclass=QueuePool,
        pool_size=_pg_pool_size,
        max_overflow=max(0, int(os.getenv("YARD_PG_POOL_MAX_OVERFLOW", "8") or "8")),
        pool_timeout=float(os.getenv("YARD_PG_POOL_TIMEOUT_SECONDS", "30") or "30"),
        pool_pre_ping=True,
        future=True,
    )

if not _is_sqlite:
    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _preserve_yard_mixed_case_columns(conn, cursor, statement, parameters, context, executemany):
        return rewrite_pg_statement(statement), parameters

if _is_sqlite:
    _sqlite_wal_lock = threading.Lock()
    _sqlite_wal_ready = False

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _rec):
        global _sqlite_wal_ready
        cur = dbapi_conn.cursor()
        # These are connection-local settings and must be applied to each
        # pooled connection.  They do not change database journal state.
        cur.execute("PRAGMA busy_timeout=30000")
        # Under WAL, synchronous=NORMAL is safe (durability is still guaranteed
        # at the WAL-checkpoint boundary) and avoids an fsync on every commit,
        # which is one of the things that makes a worker thread sit inside a
        # SQLite write for longer than necessary under concurrent load.
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        # journal_mode is database-wide and persistent.  Running it on every
        # request connection can itself block behind a writer, so initialise
        # it exactly once for this engine before normal traffic starts.
        if not _sqlite_wal_ready:
            with _sqlite_wal_lock:
                if not _sqlite_wal_ready:
                    cur.execute("PRAGMA journal_mode=WAL")
                    _sqlite_wal_ready = True
        cur.close()

def _exec(con, sql, params=None): return con.execute(text(sql), params or {})
def _fetchall_dicts(con, sql, params=None): return _exec(con, sql, params).mappings().all()
def _fetchone_scalar(con, sql, params=None): return _exec(con, sql, params).scalar_one()

def ensure_schema():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with engine.begin() as con:
        _exec(con, """CREATE TABLE IF NOT EXISTS plates(id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, plate_id TEXT, bin TEXT, type TEXT, length REAL, width REAL, thickness REAL, pieces INTEGER, weight REAL, grade TEXT, customer TEXT, status TEXT, urgency TEXT, dispatch_mode TEXT, FI_Rel_text TEXT, SBU_RelStatus TEXT, CustomerCity TEXT, Material_Status TEXT, added_at TEXT, updated_at TEXT, created_at TEXT, raw_json TEXT)""")
        _exec(con, """CREATE TABLE IF NOT EXISTS yard_transactions(id TEXT PRIMARY KEY, item_type TEXT NOT NULL, item_id TEXT NOT NULL, action TEXT NOT NULL, method TEXT NOT NULL, source_bin TEXT, dest_bin TEXT, timestamp TEXT NOT NULL, edited INTEGER NOT NULL DEFAULT 0, before_snapshot TEXT, after_snapshot TEXT, "user" TEXT, status TEXT, customer TEXT, urgency TEXT, event_time TEXT)""")
        # Basic Indices
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_plates_bin ON plates(bin)")
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_plates_pid ON plates(plate_id)")
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_tx_time ON yard_transactions(timestamp)")
        # These support the two exact dispatch-analytics history queries in
        # dashboard_routes.py.  They are additive and safe for existing data.
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_tx_action_item_when ON yard_transactions(LOWER(action), item_id, COALESCE(event_time,timestamp))")
        _exec(con, "CREATE INDEX IF NOT EXISTS idx_tx_action_status_when ON yard_transactions(LOWER(action), LOWER(status), COALESCE(event_time,timestamp))")

# -----------------------------------------------------------------------------
# Core Helpers required by other modules
# -----------------------------------------------------------------------------
_active_bins_cache_lock = threading.Lock()
_active_bins_cache = {"key": None, "data": None}

def _active_inventory_signature():
    # Cheap invalidation signature. source_version catches Google imports; the
    # aggregate catches local add/edit/move/remove operations between imports.
    with engine.connect() as con:
        row = _exec(con, """
            SELECT COUNT(*) AS n, COALESCE(MAX(id),0) AS max_id,
                   COALESCE(MAX(COALESCE(updated_at,added_at,created_at)), '') AS max_changed
            FROM plates WHERE COALESCE(status,'') != 'Dispatched'
        """).mappings().first()
    return (get_source_version(), int(row["n"] or 0), int(row["max_id"] or 0), str(row["max_changed"] or ""))

def get_active_bin_entries():
    key = _active_inventory_signature()
    with _active_bins_cache_lock:
        if _active_bins_cache["data"] is not None and _active_bins_cache["key"] == key:
            return _active_bins_cache["data"]

        # Single-flight: only one Waitress thread performs the expensive full
        # row conversion for a new inventory signature.
        with engine.connect() as con:
            rows = _fetchall_dicts(con, "SELECT * FROM plates WHERE COALESCE(status,'') != 'Dispatched' ORDER BY bin, substr(COALESCE(updated_at,added_at,created_at),1,19) ASC, id ASC")
        out: dict[str, list[dict]] = {}
        for row in rows:
            r = runtime_fix_type(dict(row))
            b = canon_bin(r.get("bin") or "")
            r["bin"] = b
            lst = out.setdefault(b, [])
            r["seq"] = len(lst)
            lst.append(r)
        _active_bins_cache["key"] = key
        _active_bins_cache["data"] = out
        return out

def _snap_to_dict(v):
    if not v: return {}
    if isinstance(v, dict): return v
    try: return json.loads(v)
    except: return {}

def log_tx(*, item_type, item_id, action, source_bin=None, dest_bin=None, before=None, after=None, user=None, status=None, customer=None, urgency=None, tx_id=None, _conn=None):
    a = (action or "").lower().strip()
    before_dict, after_dict = _snap_to_dict(before), _snap_to_dict(after)
    now_iso = utc_now_iso_z()
    ev_iso = now_iso  # Record the actual software transaction time, never the material creation time.
    target_id = tx_id if tx_id else str(uuid.uuid4())

    check_sql = "SELECT 1 FROM yard_transactions WHERE id=:id"
    if _conn is not None:
        if _conn.execute(text(check_sql), {"id": target_id}).scalar(): return
    else:
        with engine.begin() as con:
            if con.execute(text(check_sql), {"id": target_id}).scalar(): return

    row = {
        "id": target_id, "item_type": item_type, "item_id": item_id, "action": a, "method": "Bin Allocator" if a == "added" else "Manual",
        "source_bin": canon_bin(source_bin) if source_bin else None, "dest_bin": canon_bin(dest_bin) if dest_bin else None, "timestamp": now_iso,
        "edited": 1 if a in ("moved", "edited") else 0, "before_snapshot": json.dumps(before_dict, ensure_ascii=False) if before_dict else None,
        "after_snapshot": json.dumps(after_dict, ensure_ascii=False) if after_dict else None, "user": user,
        "status": status or after_dict.get("status") or before_dict.get("status"), "customer": customer or after_dict.get("customer") or before_dict.get("customer"),
        "urgency": urgency or after_dict.get("urgency") or before_dict.get("urgency"), "event_time": ev_iso,
    }
    sql = "INSERT INTO yard_transactions (id,item_type,item_id,action,method,source_bin,dest_bin,timestamp,edited,before_snapshot,after_snapshot,\"user\",status,customer,urgency,event_time) VALUES (:id,:item_type,:item_id,:action,:method,:source_bin,:dest_bin,:timestamp,:edited,:before_snapshot,:after_snapshot,:user,:status,:customer,:urgency,:event_time)"
    if _conn is not None: _conn.execute(text(sql), row)
    else:
        with engine.begin() as con: _exec(con, sql, row)

def config_provider() -> dict:
    return {
        "weights": {"rehandles": 5.0, "travel": 3.0, "utilization": 1.5, "sla": 2.5, "risk": 4.0},
        "hot_list": {"enabled": True, "horizon_hours": 48},
        "oracle": {"enabled": False} # Simplified for app.py
    }

# -----------------------------------------------------------------------------
# Dependency Injection dictionary
# -----------------------------------------------------------------------------
helpers = {
    'engine': engine, '_exec': _exec, '_fetchall_dicts': _fetchall_dicts, '_fetchone_scalar': _fetchone_scalar,
    'log_tx': log_tx, 'get_active_bin_entries': get_active_bin_entries, 'canon_bin': canon_bin,
    'utc_today_str': utc_today_str, 'config_provider': config_provider, 'to_iso_utc_z': to_iso_utc_z, '_ISO_FMT_Z': _ISO_FMT_Z
}

# -----------------------------------------------------------------------------
# Module Registration
# -----------------------------------------------------------------------------
register_auth_routes(app)
register_admin_routes(app, get_user_db)
register_action_routes(app, helpers)
register_chatbot_routes(app, engine)
register_telemetry_routes(app, engine)

from yard_layouts import register_layout_routes
layout_for_index, layout_for_3d, _enrich_layout_bins_for_tools, _anchors_from_zones = register_layout_routes(
    app, 
    helpers | {
        'canon_bay': canon_bay, 
        'BIN_OK': BIN_OK, 
        'BWP_BIN_WITH_SUFFIX': BWP_BIN_WITH_SUFFIX, 
        'BWP_BIN_OK': BWP_BIN_OK, 
        'CTL_BIN_OK': CTL_BIN_OK
    }
)
helpers['_enrich_layout_bins_for_tools'] = _enrich_layout_bins_for_tools
helpers['_anchors_from_zones'] = _anchors_from_zones

# Shared visual crane configuration: additive PostgreSQL storage + admin-only API.
from yard_crane_config import register_crane_configuration_routes, ensure_crane_configuration_schema
register_crane_configuration_routes(app, engine, get_user_db, layout_for_3d)

# -----------------------------------------------------------------------------
# Frozen Proposed FG Customer-Bin Master Mapping (read-only overlay).
# Purely additive: does not touch full_yard_layout.json, ef_grid_layout.json,
# the `plates` table, or `assigned_bins`. See fg_master.py.
# -----------------------------------------------------------------------------
def _fg_master_layout_bins():
    zones = _enrich_layout_bins_for_tools() or []
    out = []
    for z in zones:
        b = z.get('bin') or z.get('bin_id') or z.get('id')
        if b:
            out.append(str(b).replace(' ', '').upper())
    return out

from fg_master import register_fg_master_routes, init_fg_master_data
register_fg_master_routes(app, helpers, layout_bins_provider=_fg_master_layout_bins)

# -----------------------------------------------------------------------------
# NEW Yard Zone Master (PHASE 1 -- READ-ONLY planning + visualisation).
# WIP/Finishing -> Segregation -> Dispatch staging (LP3/LP7/LP9/LP11/LP12).
# Separate from the physical layout JSON, the `plates` table and the legacy
# FG Master. GET-only: no SQLite writes, no Excel parsing at runtime, no /move.
# Data lives in data/yard_zone_master.json (generated offline from Bin_List.xlsx).
# -----------------------------------------------------------------------------
try:
    from yard_zone_master import register_yard_zone_routes
    register_yard_zone_routes(app, layout_bins_provider=_fg_master_layout_bins)
except Exception as exc:
    print(f"WARNING: Yard Zone Master unavailable (Live Yard unaffected): {exc}")

# Yard -> Dispatch Zone movement planner. This is independent of the frozen FG
# customer-bin master and reads the LIVE Google/SAP source only.
from fg_master_report import register_fg_master_report_routes, run_scheduler as run_fg_movement_scheduler
from yard_zone_master import lookup_bin as lookup_yard_zone_bin, get_zone_payload as get_yard_zone_payload

def _fetch_fg_movement_rows():
    # Reports read the latest committed local snapshot; HTTP/report requests never contact Google.
    return list(fetch_sheet_rows())

fg_movement_report = register_fg_master_report_routes(
    app,
    fetch_live_rows=_fetch_fg_movement_rows,
    get_active_bin_entries=get_active_bin_entries,
    zone_lookup=lookup_yard_zone_bin,
    zone_payload_provider=get_yard_zone_payload,
)

register_api_routes(app, helpers)
register_reports_routes(app, helpers)

from yard_transactions import register_transaction_routes
prewarm_transactions = register_transaction_routes(app, helpers)

import_google_sheet_once, _sheet_refresh_loop, request_sheet_refresh = register_google_sheets_sync(helpers)

from navigate_routes import register_navigate_routes
register_navigate_routes(app, fetch_sheet_rows=fetch_sheet_rows, get_active_bin_entries=get_active_bin_entries, canon_bin=canon_bin)

from material_status_routes import register_material_status_routes
register_material_status_routes(app, helpers)

from planning_otif_routes import register_planning_otif_routes
register_planning_otif_routes(app, helpers)

from performance_aging_routes import register_performance_aging_routes
register_performance_aging_routes(app, helpers)

from dashboard_routes import register_dashboard_routes
from yard_api import _tx_is_dispatch, _norm_mode
dashboard_runtime = register_dashboard_routes(app, engine=engine, _exec=_exec, _fetchall_dicts=_fetchall_dicts, _fetchone_scalar=_fetchone_scalar, utc_today_str=utc_today_str, canon_bin=canon_bin, _tx_is_dispatch=_tx_is_dispatch, _norm_mode=_norm_mode, BAY_CODES=BAY_CODES)

# Additive, isolated scheduled report.  The module never imports app.py back,
# never fetches Google Sheets and never runs work on a Flask request thread.
# A failure to load it must not affect the live Yard application.
try:
    from yard_heatmap_whatsapp_report import start_yard_heatmap_scheduler
except Exception as exc:
    start_yard_heatmap_scheduler = None
    print(f"WARNING: Yard Heatmap WhatsApp reporter unavailable (Live Yard unaffected): {exc}")

# Loading-point stock summary + full Excel uses the same shift times/Gateway.
try:
    from yard_loading_point_stock_report import start_yard_loading_point_scheduler
except Exception as exc:
    start_yard_loading_point_scheduler = None
    print(f"WARNING: Loading Point stock reporter unavailable (Live Yard unaffected): {exc}")

from bin_allocator import register_bin_allocator_api
register_bin_allocator_api(app, get_active_bin_entries=get_active_bin_entries, zones_provider=lambda: _enrich_layout_bins_for_tools(), anchors_provider=lambda zones: _anchors_from_zones(zones), config_provider=config_provider, engine=engine, _exec=_exec)

from qr_code_generator import register_qr_code_generator
register_qr_code_generator(app)

try:
    from dispatch_suggestions_citywise import register_dispatch_suggestions_api
    prewarm_dispatch_suggestions = register_dispatch_suggestions_api(app, get_active_bin_entries=get_active_bin_entries, zones_provider=lambda: _enrich_layout_bins_for_tools()) if register_dispatch_suggestions_api else None
except Exception:
    prewarm_dispatch_suggestions = None

try:
    from dispatch import register_dispatch_page
    dispatch_api_runtime = register_dispatch_page(
        app,
        get_active_bin_entries=get_active_bin_entries,
        zones_provider=lambda: _enrich_layout_bins_for_tools(),
    )
except Exception as exc:
    dispatch_api_runtime = None
    print(f"WARNING: Dispatch page registration failed: {exc}")

try:
    from vehicle_sequencing import register_vehicle_sequencing_api
    vehicle_sequencing_service = register_vehicle_sequencing_api(
        app,
        get_active_bin_entries_fn=get_active_bin_entries,
        enrich_layout_bins_fn=_enrich_layout_bins_for_tools,
        engine=engine,
    )
except Exception as exc:
    vehicle_sequencing_service = None
    print(f"WARNING: Vehicle Sequencing registration failed: {exc}")

# -----------------------------------------------------------------------------
# Basic Page Routes
# -----------------------------------------------------------------------------
@app.get("/")
def index():
    if not session.get("user_id"): return redirect(url_for("login"))
    return render_template("index.html", assigned_bins=get_active_bin_entries(), layout_json=layout_for_index(), layout=layout_for_index())

@app.get("/allocator", endpoint="allocator")
def allocator(): return render_template("allocator.html")

@app.get("/vehicle_sequencing")
def vehicle_sequencing(): return render_template("vehicle_sequencing.html")

# -----------------------------------------------------------------------------
# Utility: discover LAN IP
# -----------------------------------------------------------------------------
def get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # doesn't even have to be reachable
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass

# -----------------------------------------------------------------------------
# Startup and Waitress
# -----------------------------------------------------------------------------
_init_lock = threading.Lock()
_init_done = False
_refresh_thread_started = False
_fg_movement_thread_started = False
_yard_heatmap_scheduler_started = False
_yard_loading_point_scheduler_started = False
_prewarm_started = False
_prewarm_start_lock = threading.Lock()

def _prewarm_step(label, fn):
    if not callable(fn):
        return
    started = time.monotonic()
    print(f"🔥 Prewarm {label}...")
    try:
        with app.app_context():
            fn()
        print(f"✅ Prewarm {label} complete: {time.monotonic() - started:.2f}s")
    except Exception as exc:
        print(f"⚠️ Prewarm {label} failed: {exc}")

def _cache_prewarm_worker():
    time.sleep(float(os.getenv("YARD_PREWARM_DELAY_SECONDS", "0.25") or "2"))
    print("🔥 Cache prewarm started")
    _prewarm_step("active bins", get_active_bin_entries)
    _prewarm_step("transactions", prewarm_transactions)
    if isinstance(dashboard_runtime, dict):
        _prewarm_step("dashboard MVT", dashboard_runtime.get("prewarm_dashboard_mvt"))
        _prewarm_step("dispatch analytics", dashboard_runtime.get("prewarm_dispatch_analytics"))
    _prewarm_step("dispatch suggestions", prewarm_dispatch_suggestions)
    _prewarm_step("dispatch", getattr(dispatch_api_runtime, "prewarm", None) if dispatch_api_runtime is not None else None)
    if vehicle_sequencing_service is not None:
        _prewarm_step("vehicle sequencing", lambda: vehicle_sequencing_service.build_snapshot(force=False))
    print("🔥 Cache prewarm complete")

def _start_cache_prewarm_once():
    global _prewarm_started
    with _prewarm_start_lock:
        if _prewarm_started:
            return
        _prewarm_started = True
    threading.Thread(target=_cache_prewarm_worker, daemon=True, name="yard-cache-prewarm").start()

def app_init_once():
    global _init_done, _refresh_thread_started, _fg_movement_thread_started, _yard_heatmap_scheduler_started
    global _yard_loading_point_scheduler_started
    if _init_done: return
    with _init_lock:
        if _init_done: return
        ensure_schema()
        # Isolated crane tables and one-time import; never touches inventory/layout.
        try:
            ensure_crane_configuration_schema(engine, app.root_path, layout_for_3d)
        except Exception as e:
            print(f"WARNING: Shared crane configuration unavailable (Live Yard unaffected): {e}")
        try:
            init_fg_master_data(engine, _exec, _fetchone_scalar)
        except Exception as e:
            print(f"⚠️ FG Master init failed (Live Yard remains unaffected): {e}")
        try:
            local_rows = list(fetch_sheet_rows() or [])
            if local_rows:
                print(f"✅ Loaded local Google snapshot: {len(local_rows)} rows")
                # Do not delay server startup on Google when a last-known-good snapshot exists.
                request_sheet_refresh()
            else:
                stats = import_google_sheet_once()
                print(f"✅ First-run startup import @ {stats.get('at')}")
        except Exception as e:
            print(f"⚠️ Startup sync failed; local data (if any) remains available: {e}")
        
        if not _refresh_thread_started and os.getenv("SHEET_ID", "2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl"):
            threading.Thread(target=_sheet_refresh_loop, daemon=True).start()
            _refresh_thread_started = True

        # Start exactly one in-process movement-report scheduler. It has its own
        # persistent shift history/duplicate-send protection and never writes yard material.
        if not _fg_movement_thread_started:
            threading.Thread(
                target=run_fg_movement_scheduler,
                kwargs={
                    "fetch_live_rows": _fetch_fg_movement_rows,
                    "get_active_bin_entries": get_active_bin_entries,
                    "zone_lookup": lookup_yard_zone_bin,
                    "zone_payload_provider": get_yard_zone_payload,
                },
                daemon=True,
                name="fg-movement-report-scheduler",
            ).start()
            _fg_movement_thread_started = True

        # Starts a daemon which waits for the next fixed IST shift.  It has its
        # own persistent ledger/idempotency protection and does not send at app
        # startup.  Any reporter failure remains isolated from the live Yard.
        if not _yard_heatmap_scheduler_started:
            try:
                if callable(start_yard_heatmap_scheduler):
                    start_yard_heatmap_scheduler(engine, app_root=app.root_path)
                _yard_heatmap_scheduler_started = True
            except Exception as e:
                _yard_heatmap_scheduler_started = True
                print(f"⚠️ Yard Heatmap WhatsApp scheduler unavailable (Live Yard remains unaffected): {e}")
        # Separate daemon/ledger; no stock report work runs in an HTTP request.
        if not _yard_loading_point_scheduler_started:
            try:
                if callable(start_yard_loading_point_scheduler):
                    start_yard_loading_point_scheduler(engine, app_root=app.root_path)
                _yard_loading_point_scheduler_started = True
            except Exception as e:
                _yard_loading_point_scheduler_started = True
                print(f"⚠️ Loading Point stock scheduler unavailable (Live Yard remains unaffected): {e}")
        _init_done = True
        _start_cache_prewarm_once()

with app.app_context(): app_init_once()

@app.before_request
def _request_timer_and_init():
    app_init_once()
    g._request_started_monotonic = time.monotonic()

@app.after_request
def _log_slow_request(response):
    started = getattr(g, "_request_started_monotonic", None)
    if started is not None:
        elapsed = time.monotonic() - started
        threshold = float(os.getenv("SLOW_REQUEST_SECONDS", "1.5") or "1.5")
        if elapsed >= threshold:
            logging.getLogger("yard.performance").warning(
                "Slow request: %s %s %.2fs status=%s", request.method, request.path, elapsed, response.status_code
            )
    return response

if __name__ == "__main__":
    app_init_once()
    
    from waitress import serve
    port = int(os.environ.get("PORT", "8026"))
    threads = int(os.environ.get("WAITRESS_THREADS", "16"))

    _BIND_LOCALHOST_ONLY = (os.getenv("BIND_LOCALHOST_ONLY") or "").strip().lower() in (
        "1", "true", "yes", "y", "on",
    )

    if _BIND_LOCALHOST_ONLY:
        host = "127.0.0.1"
    else:
        host = os.environ.get("HOST", "0.0.0.0")

    lan_ip = get_lan_ip()
    scheme = "https" if (_TRUST_PROXY or _FORCE_HTTPS) else "http"

    print("")
    print("✅ Server is starting (Waitress)...")
    print(f"   Listening on: {host}:{port}")
    print("")
    print("🌐 Access URLs:")
    print(f"   Local (this PC):      {scheme}://localhost:{port}")
    if host != "127.0.0.1":
        print(f"   LAN (other PCs):      {scheme}://{lan_ip}:{port}")
        print("   (Make sure firewall allows inbound TCP on this port.)")
    else:
        print("   LAN (other PCs):      (via IIS only — Waitress bound to localhost)")
    print("")
    print("🏷️ Bays enabled: EF, AC, DE, CD, CTL, BWP")
    print("")
    print(f"🗺️ Layout file: {os.getenv('YARD_LAYOUT_PATH', 'yard_logic/full_yard_layout.json')}")
    print("")
    
    serve(app, host=host, port=port, threads=threads)
