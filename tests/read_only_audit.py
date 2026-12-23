"""Optional read-only check of the live PostgreSQL telemetry rollout.

Run in Yard Management project: python tests/read_only_audit.py
Reads DATABASE_URL if available, otherwise prompts for the existing yard_app password.
Never prints a connection URL/password; does not change records or start Flask.
"""
import getpass
import os
from datetime import datetime

import psycopg

url = os.environ.get('DATABASE_URL','').strip().replace('postgresql+psycopg://','postgresql://',1)
settings = {'connect_timeout': 10}
if url:
    settings['conninfo'] = url
else:
    settings.update(host=os.getenv('PGHOST','127.0.0.1'),
                    port=int(os.getenv('PGPORT','5432')),
                    dbname=os.getenv('PGDATABASE','yard_management_db'),
                    user=os.getenv('PGUSER','yard_app'),
                    password=os.getenv('PGPASSWORD') or getpass.getpass('PostgreSQL yard_app password: '))

with psycopg.connect(**settings) as conn:
    with conn.cursor() as cur:
        cur.execute('SET TRANSACTION READ ONLY')
        for table in ('user_telemetry','telemetry_events_v2','telemetry_auth_events'):
            cur.execute("SELECT to_regclass(%s)", ('public.'+table,))
            exists = cur.fetchone()[0]
            if not exists:
                print(f'public.{table}: MISSING')
                continue
            cur.execute('SELECT COUNT(*) FROM public.'+table)
            print(f'public.{table}: {cur.fetchone()[0]} rows')
        cur.execute("""
            SELECT (interval_end AT TIME ZONE 'Asia/Kolkata')::date AS day,
                   COUNT(*) AS accepted_events, COUNT(DISTINCT user_id) AS distinct_users,
                   COUNT(DISTINCT (user_id,session_id)) AS observed_sessions,
                   ROUND((SUM(active_seconds)/3600.0)::numeric,3) AS estimated_active_hours
            FROM public.telemetry_events_v2
            WHERE interval_end > now()-interval '7 days'
            GROUP BY 1 ORDER BY 1 DESC
        """)
        print('\nV2 last 7 days (raw event end-date; dashboard performs precise hour boundary splits):')
        for row in cur.fetchall(): print(*row, sep=' | ')
    conn.rollback()
print('READ ONLY: no records were changed.')
