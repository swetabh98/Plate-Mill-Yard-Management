"""Create a coordinated SQLite backup set for a controlled PostgreSQL cutover.

STOP Waitress, all separate schedulers, sync jobs and scripts that write ANY
Yard/Dispatch SQLite database before running. A backup made while they are
still writing is useful for recovery, but is NOT a consistent cutover snapshot.
No production or backup database file is ever changed by this script.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path

DEFAULT_ROOT = Path(r'D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild')
DEFAULT_OUT = Path(r'D:\Yard_Postgres_Migration')

SOURCES = {
    'public': 'yard_logic/yard_data.db',
    'auth': 'yard_logic/users.db',
    'allocator': 'yard_data.db',
    'dispatch': 'instance/dispatch_state.sqlite3',
    'reports_fg': 'instance/fg_movement_report_history.db',
    'reports_lp': 'instance/loading_point_report_history.db',
    'legacy': 'data.db',
}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--project-root', type=Path,default=DEFAULT_ROOT)
    parser.add_argument('--backup-root', type=Path,default=DEFAULT_OUT)
    parser.add_argument('--writers-stopped', required=True, choices=['I_CONFIRM_ALL_WRITERS_STOPPED'])
    args=parser.parse_args()
    timestamp=datetime.now().strftime('%Y%m%d_%H%M%S')
    directory=args.backup_root / f'cutover_{timestamp}'
    if directory.exists(): raise FileExistsError(directory)
    directory.mkdir(parents=True,exist_ok=False)
    manifest={}
    for schema,relative in SOURCES.items():
        source=args.project_root / relative
        if not source.is_file() or source.stat().st_size == 0:
            raise RuntimeError(f'Required SQLite database missing or empty: {source}')
        extension='.sqlite3' if schema=='dispatch' else '.db'
        output=directory / f'{schema}_{timestamp}{extension}'
        print('Backing up:',source,flush=True)
        with sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True,timeout=120) as src:
            with sqlite3.connect(str(output)) as dst:
                src.backup(dst,pages=1000,sleep=0.25)
        with sqlite3.connect(str(output)) as check:
            integrity=check.execute('PRAGMA integrity_check').fetchone()[0]
            if integrity!='ok':raise RuntimeError(f'Backup failed integrity check: {source}: {integrity}')
            tables=check.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        manifest[schema]=str(output.resolve())
        print(f'OK: {output.name} ({tables} tables, integrity ok)',flush=True)
    filename=directory/'postgres_migration_manifest.json'
    filename.write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    print('\nALL BACKUPS COMPLETE:',filename)
    print('Keep the old SQLite databases and this backup directory unchanged.')


if __name__=='__main__':main()
