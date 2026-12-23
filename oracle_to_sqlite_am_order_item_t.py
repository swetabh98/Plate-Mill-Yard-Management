from __future__ import annotations

import argparse
import hashlib
import json
import os
import yard_pg_db as sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


# =========================
# Time helpers
# =========================
_ISO_FMT_Z = "%Y-%m-%dT%H:%M:%SZ"


def utc_now_iso_z() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime(_ISO_FMT_Z)


def as_str(v: Any) -> str:
    return "" if v is None else str(v).strip()


# rolling window is "today + yesterday" only (2 days)
def _window_today_and_yesterday() -> Tuple[date, date]:
    """
    Returns (start_date_inclusive, end_date_exclusive)
    so we fetch:
      - yesterday
      - today
    by using end_date_exclusive = tomorrow.
    """
    today = datetime.now().date()
    start = today - timedelta(days=1)   # yesterday
    end_excl = today + timedelta(days=1)  # tomorrow (exclusive)
    return start, end_excl


def _oracle_today_yesterday_where(date_col: str) -> str:
    return (
        f"TRUNC({date_col}) >= TO_DATE(:d1, 'YYYY-MM-DD') "
        f"AND TRUNC({date_col}) < TO_DATE(:d2, 'YYYY-MM-DD')"
    )


_PREFERRED_DATE_COLS = [
    "EN_DATE",
    "EN_DATE_TIME",
    "ENTRY_DATE",
    "ENTRY_DATE_TIME",
    "CREATED_DATE",
    "CREATION_DATE",
    "CREATED_AT",
    "CREATE_DATE",
    "UPDATE_DATE",
    "UPDATED_DATE",
    "UPDATED_AT",
    "LAST_UPDATE_DATE",
    "MODIFIED_DATE",
    "MODIFIED_AT",
]


# =========================
# Oracle connectivity
# =========================
def get_oracledb():
    """
    Uses python-oracledb in thick/thin mode depending on ORACLE_MODE and ORACLE_CLIENT_LIB.
    """
    import oracledb  # type: ignore

    mode = as_str(os.getenv("ORACLE_MODE") or "").lower()
    lib_dir = as_str(os.getenv("ORACLE_CLIENT_LIB") or "")

    # IMPORTANT: Your Oracle password verifier requires THICK mode.
    # If ORACLE_MODE is not set but ORACLE_CLIENT_LIB is provided, still
    # prefer THICK mode (avoids DPY-3015 when a caller forgets ORACLE_MODE).
    if (mode in ("thick", "cx")) or (mode == "" and lib_dir):
        if not lib_dir:
            raise RuntimeError(
                "ORACLE_MODE=thick but ORACLE_CLIENT_LIB is empty. "
                "Set ORACLE_CLIENT_LIB to your Instant Client folder (must contain oci.dll)."
            )
        try:
            oracledb.init_oracle_client(lib_dir=lib_dir)
        except Exception as e:
            raise RuntimeError(
                "Failed to initialize Oracle THICK mode (Instant Client).\n"
                f"ORACLE_CLIENT_LIB='{lib_dir}'\n"
                f"Error: {repr(e)}\n\n"
                "Fix tips:\n"
                "1) Confirm the folder exists and contains oci.dll\n"
                "2) Confirm 64-bit Python + 64-bit Instant Client\n"
                "3) Install Microsoft Visual C++ Redistributable (x64)\n"
            ) from e

        if hasattr(oracledb, "is_thin") and oracledb.is_thin():
            raise RuntimeError(
                "ORACLE_MODE=thick was requested, but python-oracledb is still in THIN mode.\n"
                f"ORACLE_CLIENT_LIB='{lib_dir}'\n"
                "This will cause DPY-3015 for your Oracle password verifier."
            )
    return oracledb


def oracle_connect(schema: str = ""):
    """
    Requires env:
      ORACLE_USER, ORACLE_PASSWORD, ORACLE_DSN (or ORACLE_HOST/PORT/SERVICE)
    """
    oracledb = get_oracledb()

    user = as_str(os.getenv("ORACLE_USER") or "")
    pw = as_str(os.getenv("ORACLE_PASSWORD") or "")
    dsn = as_str(os.getenv("ORACLE_DSN") or "")

    if not dsn:
        host = as_str(os.getenv("ORACLE_HOST") or "")
        port = as_str(os.getenv("ORACLE_PORT") or "1521")
        service = as_str(os.getenv("ORACLE_SERVICE") or "")
        if host and service:
            dsn = f"{host}:{port}/{service}"

    if not user or not pw or not dsn:
        raise RuntimeError("Missing ORACLE_USER / ORACLE_PASSWORD / ORACLE_DSN (or ORACLE_HOST+ORACLE_SERVICE).")

    lib_dir = as_str(os.getenv("ORACLE_CLIENT_LIB") or "")

    # If a caller accidentally connects in THIN mode, python-oracledb may raise
    # NotSupportedError (e.g., DPY-3015). Retry once in THICK mode when we have
    # ORACLE_CLIENT_LIB.
    try:
        con = oracledb.connect(user=user, password=pw, dsn=dsn)
    except Exception as e:
        msg = str(e)
        if ("DPY-3015" in msg or "password verifier" in msg.lower()) and lib_dir:
            try:
                oracledb.init_oracle_client(lib_dir=lib_dir)
                con = oracledb.connect(user=user, password=pw, dsn=dsn)
            except Exception:
                raise
        else:
            raise

    if schema:
        try:
            cur = con.cursor()
            cur.execute(f'ALTER SESSION SET CURRENT_SCHEMA = "{schema}"')
            cur.close()
        except Exception:
            pass
    return con


# =========================
# Oracle column introspection + SAFE SELECT builder
# =========================
def oracle_list_columns(con, schema: str, table: str) -> List[Tuple[str, str]]:
    """
    Returns list of (column_name, data_type) in table order.
    Uses ALL_TAB_COLUMNS so it works with or without schema.
    """
    schema_u = as_str(schema).upper()
    table_u = as_str(table).upper()

    cur = con.cursor()
    try:
        if schema_u:
            cur.execute(
                """
                SELECT column_name, data_type
                FROM all_tab_columns
                WHERE owner = :own AND table_name = :tbl
                ORDER BY column_id
                """,
                {"own": schema_u, "tbl": table_u},
            )
        else:
            cur.execute(
                """
                SELECT column_name, data_type
                FROM user_tab_columns
                WHERE table_name = :tbl
                ORDER BY column_id
                """,
                {"tbl": table_u},
            )
        rows = cur.fetchall() or []
        return [(as_str(r[0]), as_str(r[1]).upper()) for r in rows if as_str(r[0])]
    finally:
        try:
            cur.close()
        except Exception:
            pass


def oracle_select_expr(col_name: str, data_type: str) -> str:
    """
    Convert every column to TEXT in Oracle to avoid NotSupportedError in python-oracledb.
    """
    c = f'"{col_name}"'
    dt = (data_type or "").upper()

    # CLOB -> safe substring (first 4000 chars)
    if dt in ("CLOB", "NCLOB"):
        return f"DBMS_LOB.SUBSTR({c}, 4000, 1) AS \"{col_name}\""

    # BLOB/RAW/LONG RAW -> hex (first 2000 bytes)
    if dt in ("BLOB", "RAW", "LONG RAW"):
        return f"RAWTOHEX(DBMS_LOB.SUBSTR({c}, 2000, 1)) AS \"{col_name}\""

    # For dates/timestamps -> explicit formatting
    if dt == "DATE":
        return f"TO_CHAR({c}, 'YYYY-MM-DD HH24:MI:SS') AS \"{col_name}\""
    if dt.startswith("TIMESTAMP"):
        return f"TO_CHAR({c}, 'YYYY-MM-DD HH24:MI:SS.FF') AS \"{col_name}\""

    # Default: TO_CHAR works for VARCHAR/NUMBER/etc and yields TEXT
    return f"TO_CHAR({c}) AS \"{col_name}\""


# =========================
# SQLite helpers
# =========================
def sqlite_connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def sqlite_drop_and_create(con: sqlite3.Connection, table: str, cols: List[str]) -> None:
    """
    Requested behavior: Clear the table before insert (exactly the table this script writes).
    We do:
      CREATE TABLE IF NOT EXISTS ...
      DELETE FROM table
    """
    try:
        col_defs = ", ".join([f'"{c}" TEXT' for c in cols])
        con.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({col_defs})')
        con.execute(f'DELETE FROM "{table}"')
        con.commit()
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise


def sqlite_insert_many(con: sqlite3.Connection, table: str, cols: List[str], rows: List[Tuple[Any, ...]]) -> None:
    if not rows:
        return
    try:
        cols_sql = ", ".join([f'"{c}"' for c in cols])
        placeholders = ", ".join(["?"] * len(cols))
        sql = f'INSERT INTO "{table}" ({cols_sql}) VALUES ({placeholders})'
        con.executemany(sql, rows)
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise


# =========================
# Oracle -> SQLite
# =========================
def fetch_oracle_rows_as_text(
    *,
    con_oracle,
    schema: str,
    source_table: str,
    date_col: str,
    start_date: date,
    end_date_excl: date,
    arraysize: int,
    limit: Optional[int],
) -> Tuple[List[str], List[Tuple[Any, ...]], str]:
    cols = oracle_list_columns(con_oracle, schema, source_table)
    if not cols:
        raise RuntimeError(f"Could not read column list for table {source_table}. Check privileges/schema.")

    # Validate / auto-resolve date_col so Oracle query does not fail when EN_DATE doesn't exist
    col_names_upper = {as_str(cn).upper() for (cn, _) in cols}
    used_date_col = as_str(date_col)

    if used_date_col.upper() not in col_names_upper:
        for c in _PREFERRED_DATE_COLS:
            if c.upper() in col_names_upper:
                used_date_col = c
                break

    if used_date_col.upper() not in col_names_upper:
        for cn, dt in cols:
            dtu = as_str(dt).upper()
            if dtu == "DATE" or dtu.startswith("TIMESTAMP"):
                used_date_col = as_str(cn)
                break

    if used_date_col.upper() not in col_names_upper:
        raise RuntimeError(
            f"No suitable DATE/TIMESTAMP column found for filtering in table '{source_table}'. "
            f"Requested date_col='{date_col}' is not present, and no fallback date column was found."
        )

    select_list = ", ".join([oracle_select_expr(cn, dt) for (cn, dt) in cols])
    out_cols = [cn for (cn, _) in cols]

    # today + yesterday only
    where_sql = _oracle_today_yesterday_where(used_date_col)
    sql = f"""
        SELECT {select_list}
        FROM "{source_table}"
        WHERE {where_sql}
    """.strip()

    if limit is not None and limit > 0:
        sql += f" FETCH FIRST {int(limit)} ROWS ONLY"

    cur = con_oracle.cursor()
    try:
        cur.arraysize = max(1, int(arraysize))
        cur.execute(
            sql,
            {"d1": start_date.strftime("%Y-%m-%d"), "d2": end_date_excl.strftime("%Y-%m-%d")},
        )
        rows = cur.fetchall() or []
        return out_cols, rows, used_date_col
    finally:
        try:
            cur.close()
        except Exception:
            pass


def run_one_cycle(
    *,
    oracle_table: str,
    schema: str,
    sqlite_db: str,
    dest_table: str,
    preview_rows: int,
    limit: Optional[int],
    arraysize: int,
    commit_every: int,
    no_preview: bool,
    date_col: str,
) -> None:
    start_d, end_excl = _window_today_and_yesterday()

    con_oracle = oracle_connect(schema)
    con_sqlite = sqlite_connect(sqlite_db)

    try:
        cols, rows, used_date_col = fetch_oracle_rows_as_text(
            con_oracle=con_oracle,
            schema=schema,
            source_table=oracle_table,
            date_col=date_col,
            start_date=start_d,
            end_date_excl=end_excl,
            arraysize=arraysize,
            limit=limit,
        )

        sqlite_drop_and_create(con_sqlite, dest_table, cols)

        if not no_preview:
            pr = rows[: max(0, int(preview_rows))]
            print("\n================ ORACLE -> SQLITE PREVIEW ================")
            print("Table      :", oracle_table)
            print("Schema     :", schema or "(none)")
            print("SQLite DB  :", sqlite_db)
            print("SQLite tbl :", dest_table)
            print("Filter     :", f"{used_date_col} >= {start_d.isoformat()} AND < {end_excl.isoformat()} (today + yesterday)")
            print("At         :", utc_now_iso_z())
            print("Cols       :", len(cols))
            print("Preview rows:", len(pr))
            if pr:
                for i, r in enumerate(pr, 1):
                    d = {cols[j]: r[j] for j in range(len(cols))}
                    print(f"Row {i:02d}: {d}")
            print("==========================================================\n")

        total = 0
        cur = con_sqlite.cursor()
        try:
            batch: List[Tuple[Any, ...]] = []
            for r in rows:
                batch.append(tuple("" if v is None else str(v) for v in r))
                if len(batch) >= int(commit_every):
                    sqlite_insert_many(con_sqlite, dest_table, cols, batch)
                    con_sqlite.commit()
                    total += len(batch)
                    batch.clear()

            if batch:
                sqlite_insert_many(con_sqlite, dest_table, cols, batch)
                con_sqlite.commit()
                total += len(batch)
                batch.clear()
        finally:
            try:
                cur.close()
            except Exception:
                pass

        print("\n================ ORACLE -> SQLITE WRITE =================")
        print("Table      :", oracle_table)
        print("Schema     :", schema or "(none)")
        print("SQLite DB  :", sqlite_db)
        print("SQLite tbl :", dest_table)
        print("Filter     :", f"{used_date_col} >= {start_d.isoformat()} AND < {end_excl.isoformat()} (today + yesterday)")
        print("Inserted   :", total)
        print("At         :", utc_now_iso_z())
        print("==========================================================\n")

    except Exception:
        try:
            con_sqlite.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            con_oracle.close()
        except Exception:
            pass
        try:
            con_sqlite.close()
        except Exception:
            pass


# =========================
# CLI
# =========================
def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(add_help=True)

    p.add_argument("--schema", default="", help="Oracle schema/owner (optional)")
    p.add_argument("--source-table", default="AM_ORDER_ITEM_T", help="Oracle source table name")
    p.add_argument("--sqlite-db", default="yard_data.db", help="SQLite file")
    p.add_argument("--dest-table", default="oracle_AM_ORDER_ITEM_T", help="SQLite destination table name")

    p.add_argument("--preview-rows", type=int, default=8, help="Preview N rows each cycle (unless --no-preview)")
    p.add_argument("--limit", default="ALL", help="Limit rows (ALL or number)")
    p.add_argument("--arraysize", type=int, default=2000, help="Oracle cursor arraysize")
    p.add_argument("--commit-every", type=int, default=5000, help="SQLite commit batch size")
    p.add_argument("--loop", type=int, default=0, help="Loop interval seconds. 300=every 5 minutes. 0=run once.")
    p.add_argument("--no-preview", action="store_true", help="Disable preview printing")
    p.add_argument("--date-col", default="EN_DATE", help="Oracle date column used for rolling filter")

    # positional args support for your BAT:
    p.add_argument("oracle_table", nargs="?", default="", help="(positional) Oracle table name")
    p.add_argument("pos_limit", nargs="?", default="", help="(positional) ALL or number")
    p.add_argument("sqlite_db_pos", nargs="?", default="", help="(positional) SQLite db path")

    return p.parse_args(argv)


def _parse_limit(val: str) -> Optional[int]:
    s = as_str(val).upper()
    if s in ("", "ALL", "0", "NONE"):
        return None
    try:
        return max(1, int(float(s)))
    except Exception:
        return None


def main():
    args = parse_args(sys.argv[1:])

    # positional override if present
    oracle_table = as_str(args.oracle_table) or as_str(args.source_table)
    sqlite_db = as_str(args.sqlite_db_pos) or as_str(args.sqlite_db)

    # limit: positional wins if provided
    limit_raw = as_str(args.pos_limit) or as_str(args.limit)
    limit = _parse_limit(limit_raw)

    schema = as_str(args.schema)
    dest_table = as_str(args.dest_table)
    date_col = as_str(args.date_col)

    loop_seconds = int(args.loop or 0)
    no_preview = bool(args.no_preview)

    start_d, end_excl = _window_today_and_yesterday()

    if loop_seconds > 0:
        print("\n================ ORACLE -> SQLITE SYNC LOOP ================")
        print("Table      :", oracle_table)
        print("Schema     :", schema or "(none)")
        print("SQLite DB  :", sqlite_db)
        print("SQLite tbl :", dest_table)
        print("Filter     :", f"{date_col} >= {start_d.isoformat()} AND < {end_excl.isoformat()} (today + yesterday)")
        print("Interval   :", f"{loop_seconds} seconds")
        print("Started at :", utc_now_iso_z())
        print("Press CTRL+C to stop.")
        print("===========================================================\n")

    while True:
        try:
            run_one_cycle(
                oracle_table=oracle_table,
                schema=schema,
                sqlite_db=sqlite_db,
                dest_table=dest_table,
                preview_rows=int(args.preview_rows),
                limit=limit,
                arraysize=int(args.arraysize),
                commit_every=int(args.commit_every),
                no_preview=no_preview,
                date_col=date_col,
            )
        except KeyboardInterrupt:
            print("\n[STOP] Received CTRL+C. Exiting loop.")
            return
        except BaseException as e:
            print("\n[ERROR] Sync cycle failed:", repr(e))
            if loop_seconds <= 0:
                raise
            print("[WARN] Will retry after", loop_seconds, "seconds.\n")
            try:
                time.sleep(loop_seconds)
            except KeyboardInterrupt:
                print("\n[STOP] Received CTRL+C. Exiting loop.")
                return
            continue

        if loop_seconds <= 0:
            return
        try:
            time.sleep(loop_seconds)
        except KeyboardInterrupt:
            print("\n[STOP] Received CTRL+C. Exiting loop.")
            return


if __name__ == "__main__":
    main()