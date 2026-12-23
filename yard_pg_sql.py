"""Preserve the four mixed-case PostgreSQL columns belonging to ``plates``.

SQLite treated unquoted identifiers case-insensitively.  The migrated PostgreSQL
``public.plates`` table deliberately keeps its original mixed-case column names,
whereas other tables (notably ``material_status_current`` and
``dashboard_mvt_current``) have ordinary lowercase columns.  Rewriting those
other tables' column names causes PostgreSQL ``UndefinedColumn`` failures.

Only rewrite statements that actually address the plates table.  Preserve
existing quoted identifiers, SQL string literals, comments, and SQLAlchemy /
psycopg named parameters.  No business values or database data are changed.
"""
from __future__ import annotations

import re

_PRESERVED = {
    'fi_rel_text': 'FI_Rel_text',
    'sbu_relstatus': 'SBU_RelStatus',
    'customercity': 'CustomerCity',
    'material_status': 'Material_Status',
}
_TOKEN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_PLATES_TABLE = re.compile(
    r'(?i)\b(?:FROM|JOIN|UPDATE|INTO|ON|TABLE)\s+'
    r'(?:(?:IF\s+NOT\s+EXISTS)\s+)?'
    r'(?:(?:"?public"?)\s*\.\s*)?"?plates"?(?![A-Za-z0-9_])'
)


def _mask_sql_literals(statement: str) -> str:
    """Keep SQL structural positions but ignore strings/comments for table search."""
    out = []
    state = 'code'
    i = 0
    while i < len(statement):
        c = statement[i]
        two = statement[i:i + 2]
        if state == 'code':
            if two == '--':
                out.extend('  '); state = 'line'; i += 2; continue
            if two == '/*':
                out.extend('  '); state = 'block'; i += 2; continue
            if c == "'":
                out.append(' '); state = 'single'; i += 1; continue
            if c == '"':
                # Identifiers are retained; handle doubled identifier quotes.
                out.append(c); state = 'double'; i += 1; continue
            out.append(c)
        elif state == 'single':
            out.append(' ')
            if c == "'":
                if two == "''":
                    out.append(' '); i += 1
                else:
                    state = 'code'
        elif state == 'double':
            out.append(c)
            if c == '"':
                if two == '""':
                    out.append('"'); i += 1
                else:
                    state = 'code'
        elif state == 'line':
            out.append('\n' if c == '\n' else ' ')
            if c == '\n': state = 'code'
        else:
            out.append(' ')
            if two == '*/':
                out.append(' '); i += 1; state = 'code'
        i += 1
    return ''.join(out)


def rewrite_pg_statement(statement: str) -> str:
    """Quote plate-specific columns only in SQL statements referencing plates."""
    if not isinstance(statement, str):
        return statement
    lowered = statement.lower()
    if not any(key in lowered for key in _PRESERVED):
        return statement
    if not _PLATES_TABLE.search(_mask_sql_literals(statement)):
        return statement

    out = []
    state = 'code'
    i = 0
    while i < len(statement):
        c = statement[i]
        two = statement[i:i + 2]
        if state == 'code':
            if two == '--': out.append(two); state = 'comment'; i += 2; continue
            if two == '/*': out.append(two); state = 'block'; i += 2; continue
            if c == "'": out.append(c); state = 'single'; i += 1; continue
            if c == '"': out.append(c); state = 'double'; i += 1; continue
            if two == '%(':
                end = statement.find(')s', i + 2)
                if end != -1:
                    out.append(statement[i:end + 2]); i = end + 2; continue
            if c == ':' and (i == 0 or statement[i - 1] != ':'):
                match = _TOKEN.match(statement, i + 1)
                if match:
                    out.append(statement[i:match.end()]); i = match.end(); continue
            match = _TOKEN.match(statement, i)
            if match:
                word = match.group(0)
                canonical = _PRESERVED.get(word.lower())
                out.append('"' + canonical + '"' if canonical else word)
                i = match.end(); continue
            out.append(c)
        elif state == 'single':
            out.append(c)
            if c == "'":
                if two == "''": out.append("'"); i += 1
                else: state = 'code'
        elif state == 'double':
            out.append(c)
            if c == '"':
                if two == '""': out.append('"'); i += 1
                else: state = 'code'
        elif state == 'comment':
            out.append(c)
            if c == '\n': state = 'code'
        else:
            out.append(c)
            if two == '*/': out.append('/'); i += 1; state = 'code'
        i += 1
    return ''.join(out)
