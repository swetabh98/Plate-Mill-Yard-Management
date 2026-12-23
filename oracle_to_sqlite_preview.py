from __future__ import annotations

import argparse
import hashlib
import json
import os
import yard_pg_db as sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


# =========================
# Time helpers
# =========================

def utc_now_iso_z() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def as_str(v: Any) -> str:
    return "" if v is None else str(v).strip()


# Rolling window is "today + yesterday" (2 days) instead of last 7 days.
def rolling_last_7d_window() -> Tuple[date, date]:
    """
    Returns (start_date_inclusive, end_date_exclusive) for a rolling window of:
      - yesterday
      - today
    Implemented as:
      start = today - 1 day
      end   = today + 1 day (exclusive)  -> includes today
    """
    today = datetime.now().date()
    start = today - timedelta(days=1)      # yesterday
    end = today + timedelta(days=1)        # tomorrow (exclusive)
    return start, end


# WHERE clause now fetches "today + yesterday" only (using the window above).
def oracle_last_7d_where(date_col: str) -> str:
    return (
        f"TRUNC({date_col}) >= TO_DATE(:d1, 'YYYY-MM-DD') "
        f"AND TRUNC({date_col}) < TO_DATE(:d2, 'YYYY-MM-DD')"
    )


# =========================
# Oracle connectivity
# =========================

def get_oracledb():
    import oracledb  # type: ignore

    mode = as_str(os.getenv("ORACLE_MODE") or "").lower()
    lib_dir = as_str(os.getenv("ORACLE_CLIENT_LIB") or "")

    # If ORACLE_MODE is not set but ORACLE_CLIENT_LIB is provided, we still
    # prefer THICK mode. This avoids DPY-3015 (old password verifier) when a
    # caller forgets to export ORACLE_MODE=thick in the environment.
    if (mode in ("thick", "cx")) or (mode == "" and lib_dir):
        if not lib_dir:
            raise RuntimeError(
                "ORACLE_MODE=thick but ORACLE_CLIENT_LIB is empty. "
                "Set ORACLE_CLIENT_LIB to your Instant Client folder."
            )
        try:
            oracledb.init_oracle_client(lib_dir=lib_dir)
        except Exception as e:
            raise RuntimeError(
                "Failed to initialize Oracle THICK mode using Instant Client.\n"
                f"ORACLE_CLIENT_LIB='{lib_dir}'\n"
                f"Error: {repr(e)}\n\n"
                "Fix tips:\n"
                "1) Confirm this folder exists and contains oci.dll\n"
                "2) Ensure 64-bit Python with 64-bit Instant Client\n"
                "3) Install Microsoft Visual C++ Redistributable (x64)\n"
            ) from e

        # Ensure thick is active (if API is present)
        try:
            if getattr(oracledb, "is_thin")() is True:
                raise RuntimeError(
                    "ORACLE_MODE=thick was requested, but python-oracledb is still running in THIN mode.\n"
                    f"ORACLE_CLIENT_LIB='{lib_dir}'\n"
                    "This will cause DPY-3015 for your Oracle password verifier."
                )
        except AttributeError:
            pass

    return oracledb


def oracle_connect(schema: str):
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

    # Some Oracle environments require THICK mode due to older password
    # verifiers. If a caller ends up in THIN mode, python-oracledb raises
    # NotSupportedError (e.g., DPY-3015). We retry once in THICK mode if
    # ORACLE_CLIENT_LIB is available.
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
    c = f'"{col_name}"'
    dt = (data_type or "").upper()

    if dt in ("CLOB", "NCLOB"):
        return f"DBMS_LOB.SUBSTR({c}, 4000, 1) AS \"{col_name}\""

    if dt in ("BLOB", "RAW", "LONG RAW"):
        return f"RAWTOHEX(DBMS_LOB.SUBSTR({c}, 2000, 1)) AS \"{col_name}\""

    if dt == "DATE":
        return f"TO_CHAR({c}, 'YYYY-MM-DD HH24:MI:SS') AS \"{col_name}\""
    if dt.startswith("TIMESTAMP"):
        return f"TO_CHAR({c}, 'YYYY-MM-DD HH24:MI:SS.FF') AS \"{col_name}\""

    return f"TO_CHAR({c}) AS \"{col_name}\""


# =========================
# SQLite helpers
# =========================

def sqlite_connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def sqlite_ensure_and_clear_table(con: sqlite3.Connection, table: str, cols: List[str]) -> None:
    # Only touches the destination table for THIS script.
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
    end_date: date,
    arraysize: int,
    limit: Optional[int],
) -> Tuple[List[str], List[Tuple[Any, ...]]]:
    cols = oracle_list_columns(con_oracle, schema, source_table)
    if not cols:
        raise RuntimeError(f"Could not read column list for table {source_table}. Check privileges/schema.")

    select_list = ", ".join([oracle_select_expr(cn, dt) for (cn, dt) in cols])
    out_cols = [cn for (cn, _) in cols]

    where_sql = oracle_last_7d_where(date_col)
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
            {"d1": start_date.strftime("%Y-%m-%d"), "d2": end_date.strftime("%Y-%m-%d")},
        )
        rows = cur.fetchall() or []
        return out_cols, rows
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
    start_d, end_d = rolling_last_7d_window()

    con_oracle = oracle_connect(schema)
    con_sqlite = sqlite_connect(sqlite_db)

    try:
        cols, rows = fetch_oracle_rows_as_text(
            con_oracle=con_oracle,
            schema=schema,
            source_table=oracle_table,
            date_col=date_col,
            start_date=start_d,
            end_date=end_d,
            arraysize=arraysize,
            limit=limit,
        )

        sqlite_ensure_and_clear_table(con_sqlite, dest_table, cols)

        if not no_preview:
            pr = rows[: max(0, int(preview_rows))]
            print("\n================ ORACLE -> SQLITE PREVIEW ================")
            print("Table      :", oracle_table)
            print("Schema     :", schema or "(none)")
            print("SQLite DB  :", sqlite_db)
            print("SQLite tbl :", dest_table)
            print("Filter     :", f"{date_col} >= {start_d.isoformat()} AND < {end_d.isoformat()} (today + yesterday)")
            print("At         :", utc_now_iso_z())
            print("Cols       :", len(cols))
            print("Preview rows:", len(pr))
            if pr:
                for i, r in enumerate(pr, 1):
                    d = {cols[j]: r[j] for j in range(len(cols))}
                    print(f"Row {i:02d}: {d}")
            print("==========================================================\n")

        total = 0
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

        print("\n================ ORACLE -> SQLITE WRITE =================")
        print("Table      :", oracle_table)
        print("Schema     :", schema or "(none)")
        print("SQLite DB  :", sqlite_db)
        print("SQLite tbl :", dest_table)
        print("Filter     :", f"{date_col} >= {start_d.isoformat()} AND < {end_d.isoformat()} (today + yesterday)")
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
    p.add_argument("--source-table", default="POP_PRODUCTION_T", help="Oracle source table name")
    p.add_argument("--sqlite-db", default="yard_data.db", help="SQLite file")
    p.add_argument("--dest-table", default="oracle_POP_PRODUCTION_T", help="SQLite destination table name")

    p.add_argument("--preview-rows", type=int, default=8, help="Preview N rows each cycle (unless --no-preview)")
    p.add_argument("--limit", default="ALL", help="Limit rows (ALL or number)")
    p.add_argument("--loop", type=int, default=0, help="Loop interval seconds. 300=every 5 minutes. 0=run once.")
    p.add_argument("--no-preview", action="store_true", help="Disable preview printing")
    p.add_argument("--arraysize", type=int, default=2000, help="Oracle cursor arraysize")
    p.add_argument("--commit-every", type=int, default=5000, help="SQLite commit batch size")
    p.add_argument("--date-col", default="EN_DATE", help="Oracle date column used for rolling window filter")

    # Positional args support for your BAT:
    #   oracle_to_sqlite_preview.py POP_PRODUCTION_T ALL yard_data.db [SCHEMA] --loop 300 --no-preview
    p.add_argument("oracle_table", nargs="?", default="", help="(positional) Oracle table name")
    p.add_argument("pos_limit", nargs="?", default="", help="(positional) ALL or number")
    p.add_argument("sqlite_db_pos", nargs="?", default="", help="(positional) SQLite db path")
    p.add_argument("schema_pos", nargs="?", default="", help="(positional) Oracle schema/owner (optional)")

    return p.parse_args(argv)


def parse_limit(val: str) -> Optional[int]:
    s = as_str(val).upper()
    if s in ("", "ALL", "0", "NONE"):
        return None
    try:
        return max(1, int(float(s)))
    except Exception:
        return None


def main() -> None:
    args = parse_args(sys.argv[1:])

    oracle_table = as_str(args.oracle_table) or as_str(args.source_table)
    sqlite_db = as_str(args.sqlite_db_pos) or as_str(args.sqlite_db)

    limit_raw = as_str(args.pos_limit) or as_str(args.limit)
    limit = parse_limit(limit_raw)

    schema = as_str(args.schema) or as_str(args.schema_pos)
    dest_table = as_str(args.dest_table)
    date_col = as_str(args.date_col)

    loop_seconds = int(args.loop or 0)
    no_preview = bool(args.no_preview)

    start_d, end_d = rolling_last_7d_window()

    if loop_seconds > 0:
        print("\n================ ORACLE -> SQLITE SYNC LOOP ================")
        print("Table      :", oracle_table)
        print("Schema     :", schema or "(none)")
        print("SQLite DB  :", sqlite_db)
        print("SQLite tbl :", dest_table)
        print("Filter     :", f"{date_col} >= {start_d.isoformat()} AND < {end_d.isoformat()} (today + yesterday)")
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