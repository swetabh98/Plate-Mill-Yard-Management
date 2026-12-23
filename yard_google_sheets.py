# yard_google_sheets.py
import os
import csv
import io
import json
import time
import hashlib
import logging
import threading
import yard_pg_db as sqlite3
from yard_utils import (
    utc_now_iso_z, pick_event_time, to_iso_utc_z, as_str, none_if_blank,
    normalize_space, normalize_fi_rel_text, to_float, to_int
)
from yard_bins import guess_type_from_pdtype, normalize_bin, canon_bin

try:
    import requests
except Exception:
    requests = None
from urllib.request import urlopen

LOG = logging.getLogger(__name__)

SHEET_ID = (os.getenv("SHEET_ID") or "").strip() or "2PACX-1vSTxQ6lvGiCCcl-qUuAI6QK6fc0wdp43bDmx75n9PMuEUi0WP29YdVW9Q2f36C1rpcerazhb4X2VSgl"
SHEET_NAME = os.getenv("SHEET_TAB_NAME")
SHEETS_MODE = (os.getenv("GOOGLE_SHEETS_MODE") or "public").lower().strip()

# =============================================================================
# Shared, thread-safe, single-flight cache for the PRIMARY Yard/SAP Google
# Sheet. This is the ONE place in the whole application that is allowed to
# download this sheet. Every module that needs the primary sheet's rows must
# call fetch_sheet_rows() below instead of downloading it independently.
#
# Design:
#   - one process-wide cache, protected by an RLock
#   - single-flight refresh: only one thread ever has a network request for
#     this sheet in flight at a time (foreground OR background)
#   - TRUE stale-while-revalidate: an ordinary caller whose cache has gone
#     stale gets the previous cached rows back IMMEDIATELY and a background
#     daemon thread is kicked off to refresh the cache. The calling HTTP
#     request thread never performs the network I/O itself and never blocks
#     on it.
#   - stale-on-error: a failed refresh falls back to the last good rows
#     instead of failing the whole request
#   - failure cooldown: after a failed refresh, ordinary requests stop
#     triggering new background refresh attempts for a short cooldown window,
#     so a Google/proxy outage cannot turn into a retry storm
#   - source_version: every SUCCESSFUL network refresh publishes a
#     monotonically increasing integer so downstream modules (Material
#     Status, Dashboard, Vehicle Sequencing, Dispatch, Bin Allocator,
#     Navigator, ...) can cheaply tell whether the data they derived is
#     still current without re-parsing anything.
# =============================================================================

YARD_SHEET_CACHE_SECONDS = float(os.getenv("YARD_SHEET_CACHE_SECONDS", "1800") or "1800")
YARD_SHEET_SYNC_SECONDS = max(60, int(os.getenv("YARD_SHEET_SYNC_SECONDS", "1800") or "1800"))
_SNAPSHOT_DB_PATH = os.getenv("YARD_DB_PATH", "yard_logic/yard_data.db")
YARD_SHEET_REFRESH_FAILURE_COOLDOWN_SECONDS = float(
    os.getenv("YARD_SHEET_REFRESH_FAILURE_COOLDOWN_SECONDS", "30") or "30"
)
_SHEET_FETCH_TIMEOUT = (5, 30)  # (connect, read) seconds — fail fast, don't hang requests

_cache_lock = threading.RLock()
_refresh_lock = threading.Lock()
_cache = {
    "rows": [],
    "fetched_at": 0.0,          # epoch seconds of the last SUCCESSFUL fetch
    "error": None,
    "last_attempt_at": None,
    "last_success_at": None,
    "last_failure_at": None,    # epoch seconds of the last FAILED refresh
    "fetch_count": 0,
    "source_version": 0,        # increments only when a changed snapshot is committed
    "content_hash": None,
}

_http_session = None
_http_session_lock = threading.Lock()
_registered_refresh_requester = None

def fetch_live_sheet_rows_for_scheduled_job():
    """Blocking live fetch for standalone scheduled/background jobs only.

    Never call this from a Flask/Waitress request handler.
    """
    with _refresh_lock:
        return _fetch_rows_from_source()


def request_background_sheet_refresh() -> bool:
    """Request a non-blocking sync. Returns False until the app sync service is registered."""
    cb = _registered_refresh_requester
    return bool(cb()) if cb is not None else False



def _get_http_session():
    """Lazily create one shared requests.Session for connection reuse."""
    global _http_session
    if requests is None:
        return None
    if _http_session is None:
        with _http_session_lock:
            if _http_session is None:
                _http_session = requests.Session()
    return _http_session

def _gget(row: dict, key: str):
    if not row: return None
    want = key.lower().replace(" ", "").replace("_", "")
    for k, v in row.items():
        kk = str(k).strip().lower().replace(" ", "").replace("_", "")
        if kk == want: return v
    return None

def _is_published_sheet_id(sheet_id: str) -> bool:
    # Published Google Sheets (File > Share > Publish to web) use IDs of the
    # form /d/e/{PUBLISHED_ID}/pubhtml, distinct from a normal spreadsheet ID
    # used at /d/{SHEET_ID}/edit. Published IDs conventionally start with
    # "2PACX-" or are already given with the "e/" prefix.
    sid = (sheet_id or "").strip()
    return sid.startswith("2PACX-") or sid.startswith("e/")

def _fetch_rows_public_csv():
    if not SHEET_ID: return []
    if _is_published_sheet_id(SHEET_ID):
        published_id = SHEET_ID[2:] if SHEET_ID.startswith("e/") else SHEET_ID
        if SHEET_NAME:
            url = f"https://docs.google.com/spreadsheets/d/e/{published_id}/pub?output=csv&sheet={SHEET_NAME}"
        else:
            url = f"https://docs.google.com/spreadsheets/d/e/{published_id}/pub?output=csv"
    else:
        if SHEET_NAME: url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv&sheet={SHEET_NAME}"
        else: url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv"
    LOG.debug("MAIN_SHEET network fetch url=%s", url)
    session = _get_http_session()
    try:
        if session is not None:
            resp = session.get(url, timeout=_SHEET_FETCH_TIMEOUT)
            resp.raise_for_status()
            resp_text = resp.text
        else:
            with urlopen(url, timeout=_SHEET_FETCH_TIMEOUT[1]) as resp:
                resp_text = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise RuntimeError(f"GoogleSheet fetch failed: {e}") from e
    head = resp_text[:200].lower()
    if "<html" in head and "google" in head:
        raise RuntimeError("GoogleSheet response looks like HTML instead of CSV")
    buf = io.StringIO(resp_text)
    rows = list(csv.DictReader(buf))
    return rows

def _rows_from_values(values):
    if not values: return []
    header_idx = 0
    while header_idx < len(values) and all(str(c).strip() == "" for c in values[header_idx]): header_idx += 1
    if header_idx >= len(values): return []
    headers = [str(h or "").strip() for h in values[header_idx]]
    out = []
    for row in values[header_idx + 1 :]:
        if len(row) < len(headers): row = list(row) + [""] * (len(headers) - len(row))
        elif len(row) > len(headers): row = row[: len(headers)]
        d = {headers[i]: row[i] for i in range(len(headers))}
        if all(str(v).strip() == "" for v in d.values()): continue
        out.append(d)
    return out

def _fetch_rows_private_sa():
    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except Exception: raise RuntimeError("Install gspread & google-auth, or use public CSV mode.")
    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    inline = os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON")
    if inline and inline.strip().startswith("{"): creds = Credentials.from_service_account_info(json.loads(inline), scopes=scopes)
    else:
        key_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        if not key_path: raise RuntimeError("Set credentials for private mode")
        creds = Credentials.from_service_account_file(key_path, scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(SHEET_ID)
    ws = sh.worksheet(SHEET_NAME) if SHEET_NAME else sh.sheet1
    rows = _rows_from_values(ws.get_all_values())
    print(f"✅ GoogleSheet fetched rows (private): {len(rows)}")
    return rows

def _fetch_rows_from_source():
    """Perform the ACTUAL network fetch of the primary sheet (no caching)."""
    if not SHEET_ID:
        return []
    if SHEETS_MODE == "private":
        try:
            return _fetch_rows_private_sa()
        except Exception as e:
            LOG.debug("Private mode failed (%s). Falling back to public CSV.", e)
            return _fetch_rows_public_csv()
    return _fetch_rows_public_csv()


def _do_network_refresh():
    """Run the network fetch and atomically publish the result into the
    shared cache. Callers must hold _refresh_lock (single-flight) before
    calling this. This function performs blocking network I/O and must
    NEVER be called directly from an ordinary request thread except for
    the cold-start case (no cache exists yet) or an explicit
    force_refresh=True caller — see fetch_sheet_rows()."""
    t0 = time.monotonic()
    attempt_at = time.time()
    with _cache_lock:
        _cache["last_attempt_at"] = attempt_at
    try:
        rows = _fetch_rows_from_source()
        duration = time.monotonic() - t0
        with _cache_lock:
            # Replace the whole row list atomically; never mutate rows in place.
            _cache["rows"] = rows
            _cache["fetched_at"] = time.time()
            _cache["last_success_at"] = _cache["fetched_at"]
            _cache["error"] = None
            _cache["last_failure_at"] = None
            _cache["fetch_count"] += 1
            _cache["source_version"] += 1
            new_version = _cache["source_version"]
        LOG.info("MAIN_SHEET network fetch completed rows=%d duration=%.2fs version=%d", len(rows), duration, new_version)
        print(f"✅ GoogleSheet fetched rows: {len(rows)}")
        return rows
    except Exception as e:
        with _cache_lock:
            _cache["error"] = str(e)
            _cache["last_failure_at"] = time.time()
            stale_rows = _cache["rows"]
            stale_age = (time.time() - _cache["fetched_at"]) if _cache["fetched_at"] else None
        if stale_rows:
            age_txt = f"{stale_age:.0f}s" if stale_age is not None else "unknown"
            LOG.warning("MAIN_SHEET refresh failed; serving cached rows age=%s (%s)", age_txt, e)
        else:
            LOG.warning("MAIN_SHEET refresh failed; no cache available yet (%s)", e)
        raise


def _snapshot_hash(rows):
    payload = json.dumps(rows or [], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_persisted_snapshot():
    """Load the last successfully committed raw snapshot from SQLite.

    This is LOCAL ONLY. It never contacts Google and is safe for request paths.
    """
    with _cache_lock:
        if _cache["rows"]:
            return _cache["rows"]
    try:
        # Data is persisted in PostgreSQL, not at the previous SQLite path.
        # Do not skip snapshot recovery if that old .db file is absent.
        if not os.getenv('DATABASE_URL', '').startswith(('postgresql://', 'postgresql+psycopg://', 'postgres://')):
            raise RuntimeError('PostgreSQL DATABASE_URL must be configured')
        con = sqlite3.connect(_SNAPSHOT_DB_PATH, timeout=5.0)
        try:
            cur = con.execute("SELECT row_json FROM google_sheet_snapshot ORDER BY row_no")
            rows = [json.loads(r[0]) for r in cur.fetchall()]
            state = con.execute("SELECT content_hash, fetched_at, source_version FROM google_sheet_sync_state WHERE id=1").fetchone()
        finally:
            con.close()
        if rows:
            with _cache_lock:
                _cache["rows"] = rows
                _cache["fetched_at"] = time.time()
                _cache["last_success_at"] = state[1] if state else None
                _cache["content_hash"] = state[0] if state else _snapshot_hash(rows)
                _cache["source_version"] = int((state[2] if state else 0) or 0)
            LOG.info("Loaded local Google snapshot rows=%d version=%d", len(rows), _cache["source_version"])
        return rows
    except Exception as e:
        LOG.warning("Could not load persisted Google snapshot: %s", e)
        return []


def fetch_sheet_rows(force_refresh: bool = False, max_age_seconds: float | None = None, allow_stale: bool = True):
    """Return the latest LOCAL committed primary-sheet snapshot.

    This function is deliberately network-free, including when legacy callers pass
    force_refresh=True. Google synchronization is performed only by
    import_google_sheet_once()/request_sheet_refresh() in the background.
    """
    with _cache_lock:
        rows = _cache["rows"]
    if rows:
        return rows
    return _load_persisted_snapshot()


def refresh_sheet_rows():
    """Backward-compatible LOCAL read. Network refreshes are scheduler-owned."""
    return fetch_sheet_rows()


def invalidate_sheet_cache():
    """Mark the shared cache as stale so the NEXT call to fetch_sheet_rows()
    triggers a (background, non-blocking) refresh. Does not itself perform a
    network fetch or block. Intended for explicit operator "recheck live
    data" actions only — never for ordinary page/API requests. For an
    action that needs the fresh rows back immediately, call
    refresh_sheet_rows() instead."""
    # Local readers never auto-fetch from Google. Kept for API compatibility.
    return None


def get_source_version() -> int:
    """Cheap, lock-protected read of the current source_version. Downstream
    modules use this to decide whether their own derived cache/index needs
    to be rebuilt — without touching the network or re-parsing rows."""
    with _cache_lock:
        return int(_cache["source_version"])


def get_sheet_cache_status():
    """Lightweight diagnostics for the shared primary-sheet cache."""
    with _cache_lock:
        rows = _cache["rows"]
        fetched_at = _cache["fetched_at"]
        age_seconds = round(time.time() - fetched_at, 1) if fetched_at else None
        return {
            "cached_rows": len(rows),
            "cache_age_seconds": age_seconds,
            "cache_seconds_ttl": YARD_SHEET_CACHE_SECONDS,
            "last_attempt_at": _cache["last_attempt_at"],
            "last_success_at": _cache["last_success_at"],
            "last_failure_at": _cache["last_failure_at"],
            "last_error": _cache["error"],
            "refresh_in_progress": _refresh_lock.locked(),
            "network_fetch_count": _cache["fetch_count"],
            "source_version": _cache["source_version"],
            "failure_cooldown_seconds": YARD_SHEET_REFRESH_FAILURE_COOLDOWN_SECONDS,
        }

def _action_from_mvt(mvt: str) -> str:
    m = as_str(mvt)
    if m in ("601", "641"): return "removed"
    if m == "101" or not m: return "added"
    return "edited"

def snapshot_from_row(r: dict):
    batch = _gget(r, "Batch")
    material = _gget(r, "Material") or _gget(r, "Material Number")
    plate_id = as_str(batch) or as_str(material)
    obj = _gget(r, "Object") or _gget(r, "BATCH-V_PDTYPE")
    raw_bin = as_str(_gget(r, "BinNo") or _gget(r, "Batch Storage Bin"))

    pk_mat_batch = _gget(r, "PK_Mat_batch")
    pk_mat_batch_clean = as_str(pk_mat_batch).strip().upper()
    if pk_mat_batch_clean.startswith("PL"):
        itype = "Plate"
    elif pk_mat_batch_clean.startswith("CO"):
        itype = "Coil"
    else:
        itype = guess_type_from_pdtype(obj, raw_bin=raw_bin, plate_id=plate_id)

    bin_code = normalize_bin(raw_bin, itype) if raw_bin else None

    raw_material_status = _gget(r, "Material_Status") or _gget(r, "MATERIAL_STATUS") or _gget(r, "Material Status") or _gget(r, "MATERIAL STATUS")
    material_status_norm = normalize_space(raw_material_status or "")
    material_status_lower = (material_status_norm or "").lower()

    FG_MATERIAL_STATUSES = {"finished status", "tpi completed", "levelling completed", "offer to pfp/ssd", "quenching done"}
    status = "FG" if material_status_lower in FG_MATERIAL_STATUSES else "WIP"

    disp_mode = none_if_blank(_gget(r, "DispMode") or _gget(r, "Disp Mode"))
    created_iso = to_iso_utc_z(_gget(r, "TimeOfEntry")) or utc_now_iso_z()
    mvt = as_str(_gget(r, "MVT"))
    fi_rel_text = normalize_fi_rel_text(_gget(r, "FI_Rel_text"))
    sbu_relstatus = normalize_space(_gget(r, "SBU_RelStatus") or _gget(r, "SBU_Rel_text"))
    customer_name = _gget(r, "CustomerName") or _gget(r, "Sold to party Name")
    customer_city = normalize_space(_gget(r, "CustomerCity") or _gget(r, "Sold to party City"))
    material_status = normalize_space(raw_material_status)
    length_val = _gget(r, "V_LENGTH") or _gget(r, "BATCH-V_LENGTH")
    width_val = _gget(r, "V_WIDTH") or _gget(r, "BATCH-V_WIDTH")
    thickness_val = _gget(r, "V_THICKNESS") or _gget(r, "BATCH-V_THICKNESS")
    pieces_val = _gget(r, "V_PIECES") or _gget(r, "BATCH-V_PIECES")
    grade_val = _gget(r, "V_INT_GRADE") or _gget(r, "BATCH-V_INT_GRADE")

    raw_payload = {
        "Customer": _gget(r, "Customer"), "CustomerName": customer_name, "CustomerCity": customer_city,
        "Material_Status": material_status, "FI_Rel_text": fi_rel_text, "SBU_RelStatus": sbu_relstatus,
        "Object": obj, "Batch": batch, "Material": material, "MVT": mvt, "DispMode": disp_mode,
        "BinNo": raw_bin, "Qty": _gget(r, "Qty"), "TimeOfEntry": _gget(r, "TimeOfEntry"), "Status": status,
        "PK_Mat_batch": pk_mat_batch,
    }

    return {
        "plate_id": plate_id, "type": itype, "bin": canon_bin(bin_code) if bin_code else None,
        "status": status, "length": to_float(length_val), "width": to_float(width_val),
        "thickness": to_float(thickness_val), "pieces": to_int(pieces_val) or 1,
        "weight": to_float(_gget(r, "Qty")), "grade": none_if_blank(grade_val),
        "customer": none_if_blank(customer_name) or none_if_blank(_gget(r, "Customer")),
        "FI_Rel_text": fi_rel_text, "SBU_RelStatus": sbu_relstatus, "CustomerCity": customer_city,
        "Material_Status": material_status, "urgency": None, "dispatch_mode": disp_mode,
        "added_at": created_iso, "created_at": created_iso, "raw_json": json.dumps(raw_payload, ensure_ascii=False),
        "mvt": mvt, "time": created_iso,
    }

def register_google_sheets_sync(helpers):
    global _registered_refresh_requester
    engine = helpers['engine']
    _exec = helpers['_exec']
    refresh_request_lock = threading.Lock()
    refresh_requested = {"running": False}

    def _ensure_snapshot_schema(con):
        _exec(con, """CREATE TABLE IF NOT EXISTS google_sheet_snapshot(
            row_no INTEGER PRIMARY KEY, row_json TEXT NOT NULL)""")
        _exec(con, """CREATE TABLE IF NOT EXISTS google_sheet_sync_state(
            id INTEGER PRIMARY KEY, content_hash TEXT, fetched_at TEXT,
            imported_at TEXT, row_count INTEGER, source_version INTEGER NOT NULL DEFAULT 0,
            last_error TEXT)""")

    # Make persistence available before any route tries to read it.
    with engine.begin() as con:
        _ensure_snapshot_schema(con)
    _load_persisted_snapshot()

    def import_google_sheet_once() -> dict:
        """Authoritative Google -> SQLite sync. Never called by normal HTTP reads."""
        acquired = _refresh_lock.acquire(blocking=False)
        if not acquired:
            return {"unchanged": True, "busy": True, "rows_fetched": len(fetch_sheet_rows()), "at": utc_now_iso_z()}
        try:
            attempt_at = time.time()
            with _cache_lock:
                _cache["last_attempt_at"] = attempt_at
            try:
                rows = _fetch_rows_from_source()
            except Exception as e:
                with _cache_lock:
                    _cache["error"] = str(e)
                    _cache["last_failure_at"] = time.time()
                LOG.warning("Google Sheet synchronization failed; keeping last good snapshot: %s", e)
                raise

            fetched = len(rows)
            if fetched <= 0:
                raise RuntimeError("Google Sheet returned zero data rows; refusing to replace last good snapshot")
            new_hash = _snapshot_hash(rows)
            # This is a read-only lookup.  Keeping it out of a transaction is
            # important because the expensive row normalisation below must
            # never extend the lifetime of a SQLite transaction.
            with engine.connect() as con:
                state = _exec(con, "SELECT content_hash, source_version FROM google_sheet_sync_state WHERE id=1").fetchone()
                old_hash = state[0] if state else None
                old_version = int((state[1] if state else 0) or 0)
            if old_hash and old_hash == new_hash:
                now_iso = utc_now_iso_z()
                with engine.begin() as con:
                    _exec(con, "UPDATE google_sheet_sync_state SET fetched_at=:at,last_error=NULL WHERE id=1", {"at": now_iso})
                with _cache_lock:
                    _cache["rows"] = rows
                    _cache["fetched_at"] = time.time()
                    _cache["last_success_at"] = now_iso
                    _cache["last_failure_at"] = None
                    _cache["error"] = None
                    _cache["content_hash"] = new_hash
                    _cache["source_version"] = old_version
                    _cache["fetch_count"] += 1
                return {"unchanged": True, "rows_fetched": fetched, "rows_mapped": 0, "inventory": None, "source_version": old_version, "at": now_iso}

            grouped: dict[str, list[dict]] = {}
            mapped = 0
            for r in rows:
                snap = snapshot_from_row(r)
                pid = snap["plate_id"]
                if not pid:
                    continue
                act = _action_from_mvt(snap["mvt"])
                if (act != "removed") and not snap.get("bin"):
                    continue
                mapped += 1
                grouped.setdefault(pid, []).append(snap)

            prepare_started = time.perf_counter()
            current_inventory = []
            tx_to_log = []
            for pid, events in grouped.items():
                events.sort(key=lambda x: x["time"])
                prev = None
                for e in events:
                    act = _action_from_mvt(e["mvt"])
                    if act == "removed":
                        e = dict(e); e["status"] = "Dispatched"
                    if act == "added":
                        tx_to_log.append(("added", None, e.get("bin"), None, e)); prev = e
                    elif act == "removed":
                        src = (prev or {}).get("bin") or e.get("bin")
                        tx_to_log.append(("removed", src, None, prev, e)); prev = None
                    else:
                        if prev and e.get("bin") and e.get("bin") != prev.get("bin"):
                            tx_to_log.append(("moved", prev.get("bin"), e.get("bin"), prev, e))
                        else:
                            tx_to_log.append(("edited", prev.get("bin") if prev else None, e.get("bin"), prev, e))
                        prev = e
                if prev and (prev.get("status") or "").lower() != "dispatched":
                    current_inventory.append(prev)

            # Serialize every row before acquiring SQLite's single writer
            # lock.  The old implementation performed these conversions and
            # one SELECT + INSERT per transaction inside engine.begin(), which
            # kept unrelated HTTP readers waiting for the entire import.
            snapshot_rows = [
                {"row_no": i + 1, "row_json": json.dumps(row, ensure_ascii=False)}
                for i, row in enumerate(rows)
            ]
            tx_to_log.sort(key=lambda t: pick_event_time(t[3] or {}, t[4] or {}, utc_now_iso_z()))
            transaction_rows = []
            for action, src_bin, dst_bin, before, after in tx_to_log:
                before = before or {}
                after = after or {}
                blob = after or before
                pid = blob.get("plate_id") or ""
                event_time = pick_event_time(before, after, utc_now_iso_z())
                unique_str = f"sync_{pid}_{action}_{src_bin}_{dst_bin}_{event_time}"
                transaction_rows.append({
                    "id": hashlib.md5(unique_str.encode("utf-8")).hexdigest(),
                    "item_type": blob.get("type") or "Plate",
                    "item_id": pid,
                    "action": (action or "").lower().strip(),
                    "method": "Bin Allocator" if (action or "").lower().strip() == "added" else "Manual",
                    "source_bin": canon_bin(src_bin) if src_bin else None,
                    "dest_bin": canon_bin(dst_bin) if dst_bin else None,
                    "timestamp": utc_now_iso_z(),
                    "edited": 1 if (action or "").lower().strip() in ("moved", "edited") else 0,
                    "before_snapshot": json.dumps(before, ensure_ascii=False) if before else None,
                    "after_snapshot": json.dumps(after, ensure_ascii=False) if after else None,
                    "user": None,
                    "status": blob.get("status"),
                    "customer": blob.get("customer"),
                    "urgency": blob.get("urgency"),
                    "event_time": event_time,
                })

            now_iso = utc_now_iso_z()
            new_version = old_version + 1
            # One atomic transaction: raw snapshot + processed inventory + sync state + events.
            write_started = time.perf_counter()
            with engine.begin() as con:
                _ensure_snapshot_schema(con)
                _exec(con, "DELETE FROM google_sheet_snapshot")
                if snapshot_rows:
                    _exec(con, "INSERT INTO google_sheet_snapshot(row_no,row_json) VALUES (:row_no,:row_json)", snapshot_rows)
                _exec(con, "DELETE FROM plates")
                if current_inventory:
                    _exec(con, """INSERT INTO plates (bin,plate_id,type,length,width,thickness,pieces,weight,grade,customer,status,urgency,dispatch_mode,FI_Rel_text,SBU_RelStatus,CustomerCity,Material_Status,added_at,created_at,raw_json)
                       VALUES (:bin,:plate_id,:type,:length,:width,:thickness,:pieces,:weight,:grade,:customer,:status,:urgency,:dispatch_mode,:FI_Rel_text,:SBU_RelStatus,:CustomerCity,:Material_Status,:added_at,:created_at,:raw_json)""", current_inventory)
                if transaction_rows:
                    _exec(con, """INSERT INTO yard_transactions
                        (id,item_type,item_id,action,method,source_bin,dest_bin,timestamp,edited,before_snapshot,after_snapshot,"user",status,customer,urgency,event_time)
                        VALUES (:id,:item_type,:item_id,:action,:method,:source_bin,:dest_bin,:timestamp,:edited,:before_snapshot,:after_snapshot,:user,:status,:customer,:urgency,:event_time)
                        ON CONFLICT DO NOTHING""", transaction_rows)
                _exec(con, """INSERT INTO google_sheet_sync_state(id,content_hash,fetched_at,imported_at,row_count,source_version,last_error)
                    VALUES(1,:h,:at,:at,:n,:v,NULL)
                    ON CONFLICT(id) DO UPDATE SET content_hash=:h,fetched_at=:at,imported_at=:at,row_count=:n,source_version=:v,last_error=NULL""",
                    {"h": new_hash, "at": now_iso, "n": fetched, "v": new_version})

            LOG.info(
                "PERF google_sheet_import rows=%d inventory=%d transactions=%d prepare=%.3fs write_transaction=%.3fs total=%.3fs",
                fetched, len(current_inventory), len(transaction_rows),
                write_started - prepare_started, time.perf_counter() - write_started,
                time.perf_counter() - prepare_started,
            )

            with _cache_lock:
                _cache["rows"] = rows
                _cache["fetched_at"] = time.time()
                _cache["last_success_at"] = now_iso
                _cache["last_failure_at"] = None
                _cache["error"] = None
                _cache["content_hash"] = new_hash
                _cache["source_version"] = new_version
                _cache["fetch_count"] += 1
            return {"unchanged": False, "rows_fetched": fetched, "rows_mapped": mapped, "inventory": len(current_inventory), "source_version": new_version, "at": now_iso}
        finally:
            _refresh_lock.release()

    def request_sheet_refresh() -> bool:
        """Start one daemon synchronization and return immediately to the HTTP caller."""
        with refresh_request_lock:
            if refresh_requested["running"] or _refresh_lock.locked():
                return False
            refresh_requested["running"] = True
        def _worker():
            try:
                import_google_sheet_once()
            except Exception:
                LOG.exception("Background Google Sheet synchronization failed")
            finally:
                with refresh_request_lock:
                    refresh_requested["running"] = False
        threading.Thread(target=_worker, name="yard-sheet-manual-sync", daemon=True).start()
        return True

    def _sheet_refresh_loop(interval_seconds: int | None = None):
        interval_seconds = int(interval_seconds or YARD_SHEET_SYNC_SECONDS)
        LOG.info("Google synchronization worker started interval=%ss", interval_seconds)
        while True:
            # Startup already performs one controlled sync. Do not immediately fetch again.
            time.sleep(interval_seconds)
            try:
                stats = import_google_sheet_once()
                if stats.get("busy"):
                    continue
                if stats.get("unchanged"):
                    print(f"ℹ️ Google Sheet unchanged @ {stats.get('at')} ({stats.get('rows_fetched', 0)} rows)")
                else:
                    print(f"🔁 Google Sheet changed/imported @ {stats.get('at')}")
                    print(f"   Rows fetched : {stats.get('rows_fetched', 0)}")
                    print(f"   Rows mapped  : {stats.get('rows_mapped', 0)}")
                    print(f"   Inventory    : {stats.get('inventory', 0)}\n")
            except Exception as e:
                print(f"⚠️ Sheet refresh failed; continuing with last local snapshot: {e}\n")

    _registered_refresh_requester = request_sheet_refresh
    return import_google_sheet_once, _sheet_refresh_loop, request_sheet_refresh

