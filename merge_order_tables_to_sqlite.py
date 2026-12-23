from __future__ import annotations

import argparse
import hashlib
import json
import re
import yard_pg_db as sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Iterable, List, Optional, Sequence, Tuple


# =========================
# Basics
# =========================
def utc_now_iso_z() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def as_str(v) -> str:
    return "" if v is None else str(v).strip()


def safe_sqlite_ident(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_]+", "_", as_str(name))
    if not name:
        return "t"
    if name[0].isdigit():
        name = "t_" + name
    return name


def rowhash_from_values(values: Sequence[Any]) -> str:
    joined = "\x1f".join("" if v is None else str(v) for v in values)
    return hashlib.sha1(joined.encode("utf-8", errors="ignore")).hexdigest()


def utc_today_ymd() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def utc_yesterday_ymd() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")


# =========================
# SQLite connection helper
# =========================
def sqlite_connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


# =========================
# SQLite schema helpers
# =========================
def sqlite_table_exists(con: sqlite3.Connection, table: str) -> bool:
    cur = con.cursor()
    try:
        cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,))
        return cur.fetchone() is not None
    finally:
        cur.close()


def sqlite_table_columns(con: sqlite3.Connection, table: str) -> List[str]:
    cur = con.cursor()
    try:
        cur.execute(f'PRAGMA table_info("{table}")')
        return [r[1] for r in cur.fetchall()]
    finally:
        cur.close()


def sqlite_has_rowhash_pk(con: sqlite3.Connection, table: str) -> bool:
    cur = con.cursor()
    try:
        cur.execute(f'PRAGMA table_info("{table}")')
        rows = cur.fetchall()
        for _, name, _, _, _, pk in rows:
            if name == "__rowhash" and pk == 1:
                return True
        return False
    finally:
        cur.close()


def sqlite_create_table_with_rowhash_pk(con: sqlite3.Connection, table: str, cols: Sequence[str]) -> None:
    try:
        col_defs = ['"__rowhash" TEXT PRIMARY KEY']
        for c in cols:
            col_defs.append(f'"{c}" TEXT')
        con.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({", ".join(col_defs)})')
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise


def sqlite_migrate_existing_to_rowhash(con: sqlite3.Connection, table: str, cols: Sequence[str]) -> None:
    if not sqlite_table_exists(con, table):
        return
    if sqlite_has_rowhash_pk(con, table):
        return

    try:
        existing_cols = sqlite_table_columns(con, table)
        common_cols = [c for c in cols if c in existing_cols]

        old = f"{table}__old_{int(datetime.now().timestamp())}"
        con.execute(f'ALTER TABLE "{table}" RENAME TO "{old}"')
        sqlite_create_table_with_rowhash_pk(con, table, common_cols)

        cur = con.cursor()
        try:
            sel_cols_sql = ", ".join([f'"{c}"' for c in common_cols])
            cur.execute(f'SELECT {sel_cols_sql} FROM "{old}"')
            old_rows = cur.fetchall() or []

            ins_cols = ["__rowhash"] + list(common_cols)
            ins_cols_sql = ", ".join([f'"{c}"' for c in ins_cols])
            placeholders = ", ".join(["?"] * len(ins_cols))
            insert_sql = f'INSERT OR IGNORE INTO "{table}" ({ins_cols_sql}) VALUES ({placeholders})'

            payload = []
            for r in old_rows:
                r_text = [None if v is None else str(v) for v in r]
                rh = rowhash_from_values(r_text)
                payload.append(tuple([rh] + r_text))

            if payload:
                cur.executemany(insert_sql, payload)

            con.execute(f'DROP TABLE "{old}"')
        finally:
            cur.close()
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise


# =========================
# Merge logic (best-key one-to-many join)
# =========================
def build_merged_columns(cols_a: List[str], cols_p: List[str], prefix_a: str, prefix_p: str, join_key_out: str) -> List[str]:
    out_cols: List[str] = []
    out_cols.append(join_key_out)

    for c in cols_a:
        out_cols.append(f"{prefix_a}{c}")
    for c in cols_p:
        out_cols.append(f"{prefix_p}{c}")

    return out_cols


def _pick_first_existing(columns: List[str], candidates: List[str]) -> str:
    s = set(columns)
    for c in candidates:
        if c in s:
            return c
    return ""


def _trim_eq(left_sql: str, right_sql: str) -> str:
    return f"TRIM(COALESCE({left_sql},'')) = TRIM(COALESCE({right_sql},''))"


def _num_value_sql(expr: str) -> str:
    # PostgreSQL equivalent of SQLite's permissive numeric prefix matching:
    # read the first signed decimal number, or NULL when none exists.
    # This avoids PostgreSQL errors on Oracle text fields containing nonnumbers.
    value = f"TRIM(COALESCE({expr}, ''))"
    prefix = f"substring({value} FROM '^[+-]?[0-9]+(\\.[0-9]*)?([eE][+-]?[0-9]+)?')"
    return f"CASE WHEN {prefix} IS NULL THEN NULL ELSE CAST({prefix} AS DOUBLE PRECISION) END"


def iter_zip_join_rows(
    con: sqlite3.Connection,
    *,
    table_a: str,
    table_p: str,
    prefix_a: str,
    prefix_p: str,
    join_key_out: str,
    limit: Optional[int],
    chunk: int,
) -> Tuple[List[str], Iterable[Tuple[Any, ...]]]:
    cols_a = sqlite_table_columns(con, table_a)
    cols_p = sqlite_table_columns(con, table_p)

    if "ORDER_CODE" not in cols_a:
        raise RuntimeError(f'"{table_a}" does not contain ORDER_CODE')
    if "ORDER_NO" not in cols_p:
        raise RuntimeError(f'"{table_p}" does not contain ORDER_NO')

    merged_cols = build_merged_columns(cols_a, cols_p, prefix_a, prefix_p, join_key_out)

    sel_parts: List[str] = []
    sel_parts.append(f'COALESCE(a."ORDER_CODE", p."ORDER_NO") AS "{join_key_out}"')

    for c in cols_a:
        sel_parts.append(f'a."{c}" AS "{prefix_a}{c}"')
    for c in cols_p:
        sel_parts.append(f'p."{c}" AS "{prefix_p}{c}"')

    select_sql = ", ".join(sel_parts)

    # ============================================================
    # POP date filter uses EN_DATE / pop_EN_DATE (today + yesterday only)
    # Best-key one-to-many logic:
    #   - same order mandatory
    #   - for each POP row, choose best AM row in same order
    #   - AM row may repeat only when it is genuinely the best fit
    # ============================================================
    pop_date_col = _pick_first_existing(cols_p, ["pop_EN_DATE", "EN_DATE", "ENDATE", "ENTRY_DATE"])
    today = utc_today_ymd()
    yesterday = utc_yesterday_ymd()

    pop_date_filter_sql = ""
    if pop_date_col:
        pop_date_filter_sql = f"""
          AND SUBSTR(COALESCE("{pop_date_col}",''),1,10) IN ('{today}','{yesterday}')
        """

    am_item_srl_col = _pick_first_existing(cols_a, ["ITEM_SRL_NO"])
    pop_order_item_col = _pick_first_existing(cols_p, ["ORDER_ITEM_NO"])

    am_material_code_col = _pick_first_existing(cols_a, ["MATERIAL_CODE"])
    pop_plate_material_code_col = _pick_first_existing(cols_p, ["PLATE_MATERIAL_CODE"])

    am_internal_grade_col = _pick_first_existing(cols_a, ["INTERNAL_GRADE"])
    pop_internal_grade_col = _pick_first_existing(cols_p, ["INTERNAL_GRADE"])

    am_supply_condition_col = _pick_first_existing(cols_a, ["SUPPLY_CONDITION"])
    pop_supply_condition_col = _pick_first_existing(cols_p, ["SUPPLY_CONDITION"])

    am_thickness_col = _pick_first_existing(cols_a, ["THICKNESS"])
    pop_thickness_col = _pick_first_existing(cols_p, ["THICKNESS"])

    am_width_col = _pick_first_existing(cols_a, ["WIDTH"])
    pop_width_col = _pick_first_existing(cols_p, ["WIDTH"])

    am_length_col = _pick_first_existing(cols_a, ["LENGTH"])
    pop_length_col = _pick_first_existing(cols_p, ["LENGTH"])

    score_clauses: List[str] = []

    if am_item_srl_col and pop_order_item_col:
        left = f'a."{am_item_srl_col}"'
        right = f'p."{pop_order_item_col}"'
        score_clauses.append(f"CASE WHEN {_trim_eq(left, right)} THEN 1000 ELSE 0 END")

    if am_material_code_col and pop_plate_material_code_col:
        left = f'a."{am_material_code_col}"'
        right = f'p."{pop_plate_material_code_col}"'
        score_clauses.append(f"CASE WHEN {_trim_eq(left, right)} THEN 300 ELSE 0 END")

    if am_internal_grade_col and pop_internal_grade_col:
        left = f'a."{am_internal_grade_col}"'
        right = f'p."{pop_internal_grade_col}"'
        score_clauses.append(f"CASE WHEN {_trim_eq(left, right)} THEN 100 ELSE 0 END")

    if am_supply_condition_col and pop_supply_condition_col:
        left = f'a."{am_supply_condition_col}"'
        right = f'p."{pop_supply_condition_col}"'
        score_clauses.append(f"CASE WHEN {_trim_eq(left, right)} THEN 50 ELSE 0 END")

    score_expr = " + ".join(score_clauses) if score_clauses else "0"

    thickness_penalty = "0"
    if am_thickness_col and pop_thickness_col:
        left = _num_value_sql(f'a."{am_thickness_col}"')
        right = _num_value_sql(f'p."{pop_thickness_col}"')
        thickness_penalty = f"""
        CASE
            WHEN ({left}) IS NOT NULL AND ({right}) IS NOT NULL
            THEN ABS(({left}) - ({right}))
            ELSE 999999
        END
        """

    width_penalty = "0"
    if am_width_col and pop_width_col:
        left = _num_value_sql(f'a."{am_width_col}"')
        right = _num_value_sql(f'p."{pop_width_col}"')
        width_penalty = f"""
        CASE
            WHEN ({left}) IS NOT NULL AND ({right}) IS NOT NULL
            THEN ABS(({left}) - ({right}))
            ELSE 999999
        END
        """

    length_penalty = "0"
    if am_length_col and pop_length_col:
        left = _num_value_sql(f'a."{am_length_col}"')
        right = _num_value_sql(f'p."{pop_length_col}"')
        length_penalty = f"""
        CASE
            WHEN ({left}) IS NOT NULL AND ({right}) IS NOT NULL
            THEN ABS(({left}) - ({right}))
            ELSE 999999
        END
        """

    base_sql = f"""
    WITH
    am AS (
        SELECT
            rowid AS __am_rowid,
            *
        FROM "{table_a}"
        WHERE TRIM(COALESCE("ORDER_CODE",'')) <> ''
    ),
    pop AS (
        SELECT
            rowid AS __pop_rowid,
            *
        FROM "{table_p}"
        WHERE TRIM(COALESCE("ORDER_NO",'')) <> ''
        {pop_date_filter_sql}
    ),
    scored AS (
        SELECT
            {select_sql},
            p.__pop_rowid AS __pop_rowid,
            a.__am_rowid AS __am_rowid,
            ({score_expr}) AS __match_score,
            ({thickness_penalty}) AS __thickness_penalty,
            ({width_penalty}) AS __width_penalty,
            ({length_penalty}) AS __length_penalty
        FROM am a
        INNER JOIN pop p
          ON TRIM(COALESCE(a."ORDER_CODE",'')) = TRIM(COALESCE(p."ORDER_NO",''))
    ),
    ranked AS (
        SELECT
            *,
            ROW_NUMBER() OVER (
                PARTITION BY __pop_rowid
                ORDER BY
                    __match_score DESC,
                    __thickness_penalty ASC,
                    __width_penalty ASC,
                    __length_penalty ASC,
                    __am_rowid ASC
            ) AS __pick_rn
        FROM scored
    )
    SELECT {", ".join([f'"{c}"' for c in merged_cols])}
    FROM ranked
    WHERE __pick_rn = 1
    """

    if limit is not None and limit > 0:
        base_sql += f" LIMIT {int(limit)}"

    cur = con.cursor()
    cur.execute(base_sql)

    def _gen():
        nonlocal cur
        try:
            while True:
                rows = cur.fetchmany(int(chunk))
                if not rows:
                    break
                for r in rows:
                    yield r
        finally:
            try:
                cur.close()
            except Exception:
                pass

    return merged_cols, _gen()


def sqlite_upsert_rows_dedup(
    con: sqlite3.Connection,
    *,
    dest_table: str,
    cols: List[str],
    rows_iter: Iterable[Tuple[Any, ...]],
    commit_every: int = 5000,
) -> Tuple[int, int]:
    dest_table = safe_sqlite_ident(dest_table)

    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")

    if sqlite_table_exists(con, dest_table):
        sqlite_migrate_existing_to_rowhash(con, dest_table, cols)
    else:
        sqlite_create_table_with_rowhash_pk(con, dest_table, cols)

    ins_cols = ["__rowhash"] + cols
    ins_cols_sql = ", ".join([f'"{c}"' for c in ins_cols])
    placeholders = ", ".join(["?"] * len(ins_cols))
    insert_sql = f'INSERT OR IGNORE INTO "{dest_table}" ({ins_cols_sql}) VALUES ({placeholders})'

    cur = con.cursor()
    try:
        buf: List[Tuple[Any, ...]] = []
        processed = 0
        inserted = 0

        def flush():
            nonlocal inserted, processed
            if not buf:
                return
            before = con.total_changes
            cur.executemany(insert_sql, buf)
            con.commit()
            after = con.total_changes
            inserted += (after - before)
            processed += len(buf)
            buf.clear()

        for r in rows_iter:
            r_text = [None if v is None else str(v) for v in r]
            rh = rowhash_from_values(r_text)
            buf.append(tuple([rh] + r_text))
            if len(buf) >= commit_every:
                flush()

        flush()
        return processed, inserted
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass


# =========================
# Remove old merged rows
# Keep only rows whose POP date is >= yesterday (delete anything older than yesterday).
# =========================
def purge_old_merged_rows(con: sqlite3.Connection, *, out_table: str) -> int:
    out_table = safe_sqlite_ident(out_table)
    if not sqlite_table_exists(con, out_table):
        return 0

    cols_out = sqlite_table_columns(con, out_table)

    date_col_out = _pick_first_existing(
        cols_out,
        [
            "pop_EN_DATE",
            "pop_pop_EN_DATE",
            "pop_ENDATE",
            "pop_pop_ENDATE",
            "pop_ENTRY_DATE",
            "pop_pop_ENTRY_DATE",
        ],
    )
    if not date_col_out:
        return 0

    cutoff = utc_yesterday_ymd()

    cur = con.cursor()
    try:
        cur.execute(
            f"""
            DELETE FROM "{out_table}"
            WHERE SUBSTR(COALESCE("{date_col_out}",''),1,10) <> ''
              AND SUBSTR(COALESCE("{date_col_out}",''),1,10) < ?
            """,
            (cutoff,),
        )
        con.commit()
        return cur.rowcount if cur.rowcount is not None else 0
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass


# =========================
# Preview printing
# =========================
def print_preview(
    *,
    sqlite_db: str,
    table_a: str,
    table_p: str,
    out_table: str,
    join_key_out: str,
    preview_cols: List[str],
    preview_rows: List[Tuple[Any, ...]],
) -> None:
    print("\n================ SQLITE BEST-KEY MERGE PREVIEW ================")
    print("SQLite DB   :", sqlite_db)
    print("AM table    :", table_a, "(ORDER_CODE)")
    print("POP table   :", table_p, "(ORDER_NO)")
    print("OUT table   :", out_table)
    print("Mapping     :", f'{table_a}.ORDER_CODE = {table_p}.ORDER_NO (one-to-many, best-key match)')
    print("POP Filter  :", f"pop_EN_DATE IN ({utc_yesterday_ymd()}, {utc_today_ymd()})")
    print("At          :", utc_now_iso_z())
    print("Cols        :", len(preview_cols))
    print("Headings    :")
    for i, c in enumerate(preview_cols, 1):
        print(f"  {i:02d}. {c}")

    print("\nFirst rows (merged -> JSON):")
    for i, r in enumerate(preview_rows, 1):
        d = {preview_cols[j]: r[j] for j in range(len(preview_cols))}
        print(f"Row {i:02d}: {json.dumps(d, default=str, ensure_ascii=False)}")
    print("===============================================================\n")


# =========================
# Main sync cycle
# =========================
def run_one_cycle(
    *,
    sqlite_db: str,
    table_a: str,
    table_p: str,
    out_table: str,
    prefix_a: str,
    prefix_p: str,
    join_key_out: str,
    limit_arg: str,
    chunk: int,
    commit_every: int,
    show_preview: bool,
) -> None:
    limit = None
    s = as_str(limit_arg).upper()
    if s not in ("ALL", "0", ""):
        limit = int(s)

    con = sqlite_connect(sqlite_db)
    try:
        if not sqlite_table_exists(con, table_a):
            raise RuntimeError(f'Source table missing: "{table_a}" in {sqlite_db}')
        if not sqlite_table_exists(con, table_p):
            raise RuntimeError(f'Source table missing: "{table_p}" in {sqlite_db}')

        cols, rows_iter = iter_zip_join_rows(
            con,
            table_a=table_a,
            table_p=table_p,
            prefix_a=prefix_a,
            prefix_p=prefix_p,
            join_key_out=join_key_out,
            limit=limit,
            chunk=chunk,
        )

        if show_preview:
            preview_rows: List[Tuple[Any, ...]] = []
            for _ in range(10):
                try:
                    preview_rows.append(next(rows_iter))  # type: ignore
                except StopIteration:
                    break

            print_preview(
                sqlite_db=sqlite_db,
                table_a=table_a,
                table_p=table_p,
                out_table=out_table,
                join_key_out=join_key_out,
                preview_cols=cols,
                preview_rows=preview_rows,
            )

            def chained() -> Iterable[Tuple[Any, ...]]:
                for r in preview_rows:
                    yield r
                for r in rows_iter:
                    yield r

            rows_iter2 = chained()
        else:
            rows_iter2 = rows_iter

        processed, inserted = sqlite_upsert_rows_dedup(
            con,
            dest_table=out_table,
            cols=cols,
            rows_iter=rows_iter2,
            commit_every=commit_every,
        )

        purged = purge_old_merged_rows(con, out_table=out_table)

        print("================ SQLITE BEST-KEY MERGE WRITE =================")
        print("SQLite DB      :", sqlite_db)
        print("OUT table      :", out_table)
        print("Processed rows :", processed)
        print("Inserted new   :", inserted)
        print("Skipped dupes  :", processed - inserted)
        print("Purged old     :", purged)
        print("Mode           :", f"{'ALL' if limit is None else f'LIMIT {limit}'} (one-to-many, best-key match)")
        print("POP Filter     :", f"pop_EN_DATE IN ({utc_yesterday_ymd()}, {utc_today_ymd()})")
        print("At             :", utc_now_iso_z())
        print("==============================================================\n")

    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            con.close()
        except Exception:
            pass


def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(add_help=True)

    p.add_argument("--sqlite-db", default="yard_data.db", help="SQLite file (default yard_data.db)")
    p.add_argument("--am-table", default="oracle_AM_ORDER_ITEM_T", help="Source AM table (ORDER_CODE)")
    p.add_argument("--pop-table", default="oracle_POP_PRODUCTION_T", help="Source POP table (ORDER_NO)")
    p.add_argument("--out-table", default="oracle_ORDER_MERGED_T", help="Output merged table name")

    p.add_argument("--prefix-am", default="am_", help="Prefix for AM table columns in output")
    p.add_argument("--prefix-pop", default="pop_", help="Prefix for POP table columns in output")
    p.add_argument("--join-key-out", default="ORDER_ID", help="Output join key column name")

    p.add_argument("limit", nargs="?", default="ALL", help="10 / 1000 / ALL (default ALL)")

    p.add_argument("--loop", type=int, default=0, help="Loop interval seconds. 300 = every 5 minutes. 0 = run once.")
    p.add_argument("--no-preview", action="store_true", help="Do not print preview each cycle.")
    p.add_argument("--chunk", type=int, default=2000, help="SQLite fetchmany chunk size")
    p.add_argument("--commit-every", type=int, default=5000, help="SQLite batch size/commit frequency")

    return p.parse_args(argv)


def main():
    args = parse_args(sys.argv[1:])

    sqlite_db = as_str(args.sqlite_db)
    table_a = as_str(args.am_table)
    table_p = as_str(args.pop_table)
    out_table = safe_sqlite_ident(args.out_table)

    prefix_a = as_str(args.prefix_am)
    prefix_p = as_str(args.prefix_pop)
    join_key_out = as_str(args.join_key_out)

    interval = int(args.loop or 0)
    show_preview = not bool(args.no_preview)

    if interval <= 0:
        run_one_cycle(
            sqlite_db=sqlite_db,
            table_a=table_a,
            table_p=table_p,
            out_table=out_table,
            prefix_a=prefix_a,
            prefix_p=prefix_p,
            join_key_out=join_key_out,
            limit_arg=as_str(args.limit),
            chunk=int(args.chunk),
            commit_every=int(args.commit_every),
            show_preview=show_preview,
        )
        return

    print("\n================ SQLITE BEST-KEY MERGE SYNC LOOP ================")
    print("SQLite DB  :", sqlite_db)
    print("AM table   :", table_a, "(ORDER_CODE)")
    print("POP table  :", table_p, "(ORDER_NO)")
    print("OUT table  :", out_table)
    print("Mapping    :", f'{table_a}.ORDER_CODE = {table_p}.ORDER_NO (one-to-many, best-key match)')
    print("POP Filter :", f"pop_EN_DATE IN ({utc_yesterday_ymd()}, {utc_today_ymd()})")
    print("Interval   :", f"{interval} seconds")
    print("Started at :", utc_now_iso_z())
    print("Press CTRL+C to stop.")
    print("===============================================================\n")

    while True:
        try:
            run_one_cycle(
                sqlite_db=sqlite_db,
                table_a=table_a,
                table_p=table_p,
                out_table=out_table,
                prefix_a=prefix_a,
                prefix_p=prefix_p,
                join_key_out=join_key_out,
                limit_arg=as_str(args.limit),
                chunk=int(args.chunk),
                commit_every=int(args.commit_every),
                show_preview=show_preview,
            )
        except KeyboardInterrupt:
            print("\n[STOP] Received CTRL+C. Exiting loop.")
            return
        except BaseException as e:
            print("\n[ERROR] Merge cycle failed:", repr(e))
            print("[WARN] Will retry after", interval, "seconds.\n")
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                print("\n[STOP] Received CTRL+C. Exiting loop.")
                return
            continue

        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[STOP] Received CTRL+C. Exiting loop.")
            return


if __name__ == "__main__":
    main()