# oracle_sync.py
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

# --- your existing helpers (keep minimal) ---
_ISO_FMT_Z = "%Y-%m-%dT%H:%M:%SZ"

def utc_now_iso_z() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime(_ISO_FMT_Z)

def as_str(v) -> str:
    return "" if v is None else str(v).strip()

def safe_float(v):
    try:
        s = as_str(v).replace(",", "")
        return float(s) if s else None
    except Exception:
        return None

def safe_int(v, default=0):
    try:
        s = as_str(v).replace(",", "")
        return int(float(s)) if s else default
    except Exception:
        return default

# --- SQLite engine (same DB as app.py uses) ---
DB_PATH = os.getenv("YARD_DB_PATH", "yard_logic/yard_data.db")
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
if not DATABASE_URL.startswith("postgresql+psycopg://"):
    raise RuntimeError("PostgreSQL DATABASE_URL required; SQLite fallback is disabled.")
engine = create_engine(DATABASE_URL, poolclass=QueuePool, pool_pre_ping=True, future=True)

def _exec(con, sql, params=None):
    return con.execute(text(sql), params or {})

# --- Oracle connection (THICK mode recommended) ---
def oracle_connect():
    import oracledb

    mode = (os.getenv("ORACLE_MODE") or "thick").strip().lower()
    lib_dir = (os.getenv("ORACLE_CLIENT_LIB") or "").strip()

    # init thick client if requested
    if mode in ("thick", "cx"):
        try:
            if lib_dir:
                oracledb.init_oracle_client(lib_dir=lib_dir)
            else:
                oracledb.init_oracle_client()
        except Exception:
            # ignore "already initialized" or similar
            pass

    user = as_str(os.getenv("ORACLE_USER"))
    pwd  = as_str(os.getenv("ORACLE_PASSWORD"))
    dsn  = as_str(os.getenv("ORACLE_DSN"))

    if not (user and pwd and dsn):
        raise RuntimeError("Missing ORACLE_USER / ORACLE_PASSWORD / ORACLE_DSN environment variables.")

    return oracledb.connect(user=user, password=pwd, dsn=dsn)

# --- YOUR Oracle SQL snapshot query ---
# Replace this query with your actual MES schema query.
# Important: return columns with names that match the mapping below, or adjust mapping.
ORACLE_SQL_INVENTORY = os.getenv("ORACLE_SQL_INVENTORY") or """
SELECT
  item_id       AS item_id,
  item_type     AS item_type,
  bin           AS bin,
  seq           AS seq,
  customer      AS customer,
  grade         AS grade,
  reservation   AS reservation,
  qc_status     AS qc_status,
  urgency       AS urgency,
  dispatch_mode AS dispatch_mode,
  length        AS length,
  width         AS width,
  thickness     AS thickness,
  weight        AS weight,
  pieces        AS pieces,
  added_at      AS added_at,
  created_at    AS created_at,
  updated_at    AS updated_at
FROM MES_YARD_INVENTORY
WHERE bin IS NOT NULL
"""

def sync_oracle_to_sqlite():
    snap_at = utc_now_iso_z()

    # --- acquire a simple lock to avoid concurrent sync ---
    with engine.begin() as con:
        lock = _exec(con, "SELECT locked FROM oracle_sync_lock WHERE id=1").scalar_one()
        if int(lock) == 1:
            raise RuntimeError("Oracle sync lock is active. Another sync may be running.")
        _exec(con, "UPDATE oracle_sync_lock SET locked=1, locked_at=:t WHERE id=1", {"t": snap_at})

    rows_written = 0
    try:
        con_oracle = oracle_connect()
        try:
            cur = con_oracle.cursor()
            try:
                cur.execute(ORACLE_SQL_INVENTORY)
                cols = [c[0].lower() for c in (cur.description or [])]

                fetched = []
                for r in cur.fetchall():
                    d = {cols[i]: r[i] for i in range(len(cols))}
                    item_id = as_str(d.get("item_id") or d.get("plate_id") or d.get("id"))
                    if not item_id:
                        continue

                    fetched.append({
                        "item_id": item_id,
                        "item_type": as_str(d.get("item_type") or d.get("type") or "Plate"),
                        "bin": as_str(d.get("bin") or d.get("bin_code") or ""),
                        "seq": safe_int(d.get("seq") or 0, 0),

                        "customer": as_str(d.get("customer") or ""),
                        "grade": as_str(d.get("grade") or ""),
                        "reservation": as_str(d.get("reservation") or ""),
                        "qc_status": as_str(d.get("qc_status") or ""),
                        "urgency": as_str(d.get("urgency") or ""),
                        "dispatch_mode": as_str(d.get("dispatch_mode") or ""),

                        "length": safe_float(d.get("length")),
                        "width": safe_float(d.get("width")),
                        "thickness": safe_float(d.get("thickness")),
                        "weight": safe_float(d.get("weight")),
                        "pieces": safe_int(d.get("pieces") or 1, 1),

                        "added_at": as_str(d.get("added_at") or ""),
                        "created_at": as_str(d.get("created_at") or ""),
                        "updated_at": as_str(d.get("updated_at") or ""),

                        "raw_json": json.dumps(d, default=str, ensure_ascii=False),
                        "snapshot_at": snap_at,
                    })

            finally:
                try: cur.close()
                except Exception: pass
        finally:
            try: con_oracle.close()
            except Exception: pass

        # --- write to SQLite as a replace-all snapshot ---
        with engine.begin() as con:
            _exec(con, "DELETE FROM oracle_inventory_snapshot")
            if fetched:
                _exec(
                    con,
                    """
                    INSERT INTO oracle_inventory_snapshot
                      (item_id,item_type,bin,seq,customer,grade,reservation,qc_status,urgency,dispatch_mode,
                       length,width,thickness,weight,pieces,added_at,created_at,updated_at,raw_json,snapshot_at)
                    VALUES
                      (:item_id,:item_type,:bin,:seq,:customer,:grade,:reservation,:qc_status,:urgency,:dispatch_mode,
                       :length,:width,:thickness,:weight,:pieces,:added_at,:created_at,:updated_at,:raw_json,:snapshot_at)
                    """,
                    fetched,
                )
                rows_written = len(fetched)

            _exec(
                con,
                "INSERT INTO oracle_sync_log(snapshot_at, ok, rows, message, error) VALUES(:t, 1, :r, :m, NULL)",
                {"t": snap_at, "r": rows_written, "m": "Sync OK"},
            )

    except Exception as e:
        with engine.begin() as con:
            _exec(
                con,
                "INSERT INTO oracle_sync_log(snapshot_at, ok, rows, message, error) VALUES(:t, 0, 0, :m, :e)",
                {"t": snap_at, "m": "Sync FAILED", "e": str(e)},
            )
        raise
    finally:
        # release lock
        with engine.begin() as con:
            _exec(con, "UPDATE oracle_sync_lock SET locked=0, locked_at=NULL WHERE id=1")

    return rows_written, snap_at

if __name__ == "__main__":
    n, t = sync_oracle_to_sqlite()
    print(f"✅ Oracle snapshot stored in SQLite. rows={n}, snapshot_at={t}")
