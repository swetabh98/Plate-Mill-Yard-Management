"""READ-ONLY Yard Management PostgreSQL connection and schema preflight.

Runs no Flask application code, sends no alerts, starts no schedulers,
changes no rows, and never binds the Yard Management port (8026).
This is a database preflight, NOT proof that every web API works.
"""
from __future__ import annotations

import getpass
import os
import sys

import psycopg

REQUIRED_SCHEMAS = ('public', 'auth', 'allocator', 'reports_fg', 'reports_lp', 'legacy', 'dispatch')


def connect():
    url = (os.getenv('DATABASE_URL') or '').strip()
    if url:
        if not url.startswith(('postgresql://', 'postgres://', 'postgresql+psycopg://')):
            raise RuntimeError('DATABASE_URL is not a PostgreSQL URL')
        conn = psycopg.connect(url.replace('postgresql+psycopg://', 'postgresql://', 1), connect_timeout=10)
    else:
        conn = psycopg.connect(
            dbname=os.getenv('PGDATABASE', 'yard_management_db'),
            user=os.getenv('PGUSER', 'yard_app'),
            host=os.getenv('PGHOST', '127.0.0.1'),
            port=int(os.getenv('PGPORT', '5432')),
            password=getpass.getpass('PostgreSQL yard_app password: '),
            connect_timeout=10,
        )
    conn.read_only = True
    return conn


def main():
    tests = (
        ('public.plates', 'SELECT "Material_Status", "FI_Rel_text", "SBU_RelStatus", "CustomerCity" FROM public.plates LIMIT 1'),
        ('public.yard_transactions', 'SELECT "user", action FROM public.yard_transactions LIMIT 1'),
        ('public.material_status_current', 'SELECT material_status FROM public.material_status_current LIMIT 1'),
        ('public.dashboard_mvt_current', 'SELECT material_status FROM public.dashboard_mvt_current LIMIT 1'),
        ('auth.users', 'SELECT id, email FROM auth.users LIMIT 1'),
        ('allocator.oracle_AM_ORDER_ITEM_T', 'SELECT __sqlite_rowid FROM allocator."oracle_AM_ORDER_ITEM_T" LIMIT 1'),
        ('allocator.oracle_POP_PRODUCTION_T', 'SELECT __sqlite_rowid FROM allocator."oracle_POP_PRODUCTION_T" LIMIT 1'),
        ('dispatch.dispatch_plans', 'SELECT id, loading_date FROM dispatch.dispatch_plans LIMIT 1'),
        ('reports_lp.shift_snapshots', 'SELECT id FROM reports_lp.shift_snapshots LIMIT 1'),
        ('reports_fg.report_history', 'SELECT id FROM reports_fg.report_history LIMIT 1'),
    )
    with connect() as con:
        with con.cursor() as cur:
            cur.execute('SELECT current_database()')
            dbname = cur.fetchone()[0]
            if dbname != 'yard_management_db':
                raise RuntimeError(f'Unexpected database: {dbname!r}')
            cur.execute('''SELECT table_schema, COUNT(*) FROM information_schema.tables
                           WHERE table_schema = ANY(%s) AND table_type='BASE TABLE'
                           GROUP BY table_schema''', (list(REQUIRED_SCHEMAS),))
            counts = dict(cur.fetchall())
            missing = [s for s in REQUIRED_SCHEMAS if counts.get(s, 0) < 1]
            if missing:
                raise RuntimeError(f'Missing database schema tables: {missing}')
            print('Schema inventory:', ', '.join(f'{s}={counts.get(s, 0)}' for s in REQUIRED_SCHEMAS))
            if sum(counts.values()) < 40:
                raise RuntimeError('Expected at least 40 migrated tables')
            for label, sql in tests:
                cur.execute(sql)
                cur.fetchone()
                print('OK', label)
            for table in ('oracle_AM_ORDER_ITEM_T', 'oracle_POP_PRODUCTION_T'):
                cur.execute('SELECT pg_get_serial_sequence(%s, %s)', (f'"allocator"."{table}"', '__sqlite_rowid'))
                if not cur.fetchone()[0]:
                    raise RuntimeError(f'Oracle compatibility identity sequence missing: {table}')
                print('OK identity sequence', table)
    print('READONLY_DB_PREFLIGHT: PASS')
    print('No database rows were modified; Waitress was not started.')
    print('This does not replace the final fresh backup/migration or functional testing.')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'READONLY_DB_PREFLIGHT: FAIL: {type(exc).__name__}: {exc}', file=sys.stderr)
        sys.exit(1)
