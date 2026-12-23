# oracle_preview.py
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, List, Tuple


def utc_now_iso_z() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def as_str(v) -> str:
    return "" if v is None else str(v).strip()


_CLIENT_INIT_DONE = False


def oracle_connect():
    """
    Connects using python-oracledb in THICK mode (Instant Client).
    Requires env vars:
      ORACLE_USER, ORACLE_PASSWORD, ORACLE_DSN
      ORACLE_CLIENT_LIB (Instant Client folder containing oci.dll)
      ORACLE_MODE=thick
    """
    global _CLIENT_INIT_DONE
    import oracledb

    mode = (os.getenv("ORACLE_MODE") or "thin").strip().lower()
    lib_dir = as_str(os.getenv("ORACLE_CLIENT_LIB"))

    if mode in ("thick", "cx") and not _CLIENT_INIT_DONE:
        print(f"[oracle_preview] ORACLE_MODE={mode}")
        print("[oracle_preview] Initializing Oracle Client...")
        print(f"[oracle_preview] ORACLE_CLIENT_LIB={lib_dir}")

        if not lib_dir:
            raise RuntimeError("ORACLE_CLIENT_LIB not set. It must point to Instant Client folder containing oci.dll")

        try:
            oracledb.init_oracle_client(lib_dir=lib_dir)
        except Exception:
            # If already initialized in-process, python-oracledb raises; ignore.
            pass

        try:
            cv = oracledb.clientversion()
            print(f"[oracle_preview] Oracle clientversion: {cv}")
        except Exception:
            pass

        _CLIENT_INIT_DONE = True

    user = as_str(os.getenv("ORACLE_USER"))
    pwd = as_str(os.getenv("ORACLE_PASSWORD"))
    dsn = as_str(os.getenv("ORACLE_DSN"))

    if not (user and pwd and dsn):
        raise RuntimeError("Missing ORACLE_USER / ORACLE_PASSWORD / ORACLE_DSN")

    return oracledb.connect(user=user, password=pwd, dsn=dsn)


def _fetch_preview(table: str, limit: int) -> Tuple[List[str], List[Tuple[Any, ...]]]:
    # Safer: avoid ORDER BY unless needed, keep it fast
    sql = f"SELECT * FROM {table} WHERE ROWNUM <= :n"

    con = oracle_connect()
    try:
        cur = con.cursor()
        try:
            cur.execute(sql, {"n": int(limit)})
            cols = [c[0] for c in (cur.description or [])]
            rows = cur.fetchall()
            return cols, rows
        finally:
            try:
                cur.close()
            except Exception:
                pass
    finally:
        try:
            con.close()
        except Exception:
            pass


def preview_table(table_name: str, limit: int = 10) -> None:
    table = as_str(table_name)
    if not table:
        raise ValueError("table_name is required")

    cols, rows = _fetch_preview(table, limit)

    print("\n================ ORACLE PREVIEW ================")
    print("Table:", table)
    print("At   :", utc_now_iso_z())
    print("Cols :", len(cols))
    print("Headings:")
    for i, c in enumerate(cols, 1):
        print(f"  {i:02d}. {c}")

    print("\nFirst rows:")
    for r_i, r in enumerate(rows, 1):
        d = {cols[i]: r[i] for i in range(len(cols))}
        print(f"Row {r_i:02d}: {json.dumps(d, default=str, ensure_ascii=False)}")

    print("================================================\n")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python oracle_preview.py <TABLE_NAME> [LIMIT]")
        raise SystemExit(2)

    table = sys.argv[1]
    limit = int(sys.argv[2]) if len(sys.argv) >= 3 else 10
    preview_table(table, limit=limit)
