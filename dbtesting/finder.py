"""Finder: search across every table of one or more connected databases.

Two kinds of search:
  - by column NAME: a schema-only lookup (uses the cached catalog, see schema.py) - which tables have a column
    called this?
  - by a VALUE: a live, read-only search of the data itself - which tables/columns hold a cell equal to this?
    Only columns whose type can hold the value are looked at (text columns always; numeric columns only when the
    value itself looks numeric); binary/LOB/JSON-ish columns are skipped. One query per table (every candidate
    column OR'd together), never one query per column, so a wide table does not mean a storm of round trips.
"""
import re

from . import schema
from .executor import QueryError, jsonable, open_readonly

MAX_TABLES_SCANNED = 500          # a safety ceiling so a huge schema cannot run forever
DEFAULT_ROW_LIMIT = 50
IDENT = re.compile(r'^[A-Za-z_][\w$#]*$')

TEXT_HINTS = ('char', 'text', 'clob', 'string', 'uuid', 'enum')
NUMBER_HINTS = ('int', 'numeric', 'decimal', 'number', 'float', 'double', 'real', 'money', 'serial', 'bit')
SKIP_HINTS = ('blob', 'binary', 'raw', 'image', 'bytea', 'json', 'xml', 'geometry', 'geography', 'bfile', 'rowid',
             'cursor', 'ref')


def _kind(dtype):
    """'text' / 'number' / None (not searched: binary, JSON, date/time, or an unrecognised type)."""
    d = (dtype or '').lower()
    if any(h in d for h in SKIP_HINTS):
        return None
    if any(h in d for h in NUMBER_HINTS):
        return 'number'
    if any(h in d for h in TEXT_HINTS):
        return 'text'
    return None


def _looks_numeric(value):
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


def _as_number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return float(value)


def _quote(db_type, ident):
    if db_type in ('mysql', 'mariadb'):
        return '`' + ident.replace('`', '') + '`'
    if db_type == 'sqlserver':
        return '[' + ident.replace(']', '') + ']'
    return '"' + ident.replace('"', '') + '"'


def _qualified(db_type, schema_name, table_name):
    t = _quote(db_type, table_name)
    return f'{_quote(db_type, schema_name)}.{t}' if schema_name and db_type != 'sqlite' else t


def _ph(db_type, idx):
    if db_type == 'oracle':
        return f':{idx + 1}'
    return '%s' if db_type in ('mysql', 'mariadb', 'postgresql', 'sqlserver') else '?'


def _select_sql(db_type, cols_sql, qualified, where_sql, limit):
    if db_type == 'sqlserver':
        return f'SELECT TOP {limit} {cols_sql} FROM {qualified} WHERE {where_sql}'
    if db_type == 'oracle':
        return f'SELECT {cols_sql} FROM {qualified} WHERE ({where_sql}) AND ROWNUM <= {limit}'
    return f'SELECT {cols_sql} FROM {qualified} WHERE {where_sql} LIMIT {limit}'


def find_columns(connections, column_name):
    """[{connection_id, connection, schema, table, column, type}] - every column named `column_name` (case-
    insensitive, exact) across the cached schema of `connections`. A connection whose schema was never loaded is
    read once (and cached) so a first search still finds something; a connection that fails to read stays silent
    here (Explorer already surfaces connection problems) and is simply skipped."""
    needle = (column_name or '').strip().lower()
    if not needle:
        return []
    hits = []
    for c in connections:
        if not c.schema_loaded_at:
            try:
                schema.refresh(c)
            except Exception:
                continue
        for t in schema.tables_of(c):
            for col, dtype in t['columns']:
                if col.lower() == needle:
                    hits.append({'connection_id': c.pk, 'connection': c.name, 'schema': t['schema'],
                                'table': t['name'], 'column': col, 'type': dtype})
    return hits


def _candidates(table, value_is_numeric):
    """[(column, kind)] of a table's columns worth comparing `value` against."""
    out = []
    for col, dtype in table['columns']:
        if not IDENT.match(col):
            continue
        kind = _kind(dtype)
        if kind == 'text' or (kind == 'number' and value_is_numeric):
            out.append((col, kind))
    return out


def _search_table(cur, db_type, schema_name, table_name, candidate, value, full_row, row_limit):
    """One query against one table. Returns (matched_columns: set, rows: [{matched_columns, row}])."""
    if not candidate or not IDENT.match(table_name) or (schema_name and not IDENT.match(schema_name)):
        return set(), []
    qualified = _qualified(db_type, schema_name, table_name)
    conds, params = [], []
    for col, kind in candidate:
        qcol = _quote(db_type, col)
        ph = _ph(db_type, len(params))
        if kind == 'number':
            conds.append(f'{qcol} = {ph}')
            params.append(_as_number(value))
        else:
            conds.append(f'UPPER({qcol}) = UPPER({ph})')
            params.append(str(value))
    select_cols = [c for c, _ in candidate]
    cols_sql = ', '.join(_quote(db_type, c) for c in select_cols)
    limit = row_limit if full_row else max(20, len(candidate))
    sql = _select_sql(db_type, cols_sql, qualified, ' OR '.join(conds), limit)
    cur.execute(sql, params)
    needle = str(value).strip().upper()
    found, out_rows = set(), []
    for row in cur.fetchall():
        row_map = dict(zip(select_cols, row))
        matched_here = []
        for col, kind in candidate:
            v = row_map.get(col)
            if v is None:
                continue
            if kind == 'number':
                if _looks_numeric(v) and _as_number(v) == _as_number(value):
                    matched_here.append(col)
            elif str(v).strip().upper() == needle:
                matched_here.append(col)
        found.update(matched_here)
        if full_row and matched_here:
            out_rows.append({'matched_columns': matched_here, 'row': {k: jsonable(v) for k, v in row_map.items()}})
    return found, out_rows


def find_value(connections, value, full_row=False, row_limit=DEFAULT_ROW_LIMIT):
    """[{connection_id, connection, schema, table, columns, rows}] - every table of `connections` holding a cell
    equal to `value`. `rows` is [] unless full_row is True, in which case it holds the whole matching row(s) (up
    to row_limit per table) with which columns matched noted on each. A connection that cannot be read is reported
    as one result with an 'error' key instead of being silently dropped."""
    text = '' if value is None else str(value).strip()
    if not text:
        return []
    numeric = _looks_numeric(text)
    row_limit = max(1, min(int(row_limit or DEFAULT_ROW_LIMIT), 500))
    results, scanned = [], 0
    for c in connections:
        if not c.schema_loaded_at:
            try:
                schema.refresh(c)
            except Exception as exc:
                results.append({'connection_id': c.pk, 'connection': c.name, 'error': str(exc)[:300]})
                continue
        tables = schema.tables_of(c)
        if not tables:
            continue
        try:
            conn = open_readonly(c)
        except QueryError as exc:
            results.append({'connection_id': c.pk, 'connection': c.name, 'error': str(exc)})
            continue
        try:
            cur = conn.cursor()
            for t in tables:
                if scanned >= MAX_TABLES_SCANNED:
                    break
                candidate = _candidates(t, numeric)
                if not candidate:
                    continue
                scanned += 1
                try:
                    found, rows = _search_table(cur, c.db_type, t['schema'], t['name'], candidate, text,
                                                full_row, row_limit)
                except Exception:
                    continue                      # a single odd table (permissions, exotic type...) never aborts the search
                if found:
                    results.append({'connection_id': c.pk, 'connection': c.name, 'schema': t['schema'],
                                    'table': t['name'], 'columns': sorted(found), 'rows': rows})
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            conn.close()
    return results
