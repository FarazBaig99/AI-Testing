"""Finder: search across every table of one or more connected databases.

One search, two optional parts that can be used together or alone:
  - COLUMN NAME(S): restricts which columns are looked at (schema-only, from the cached catalog - see schema.py).
    Given alone, this is a pure schema lookup: which tables have a column with one of these names?
  - VALUE(S): a live, read-only search of the data itself. Given alone, every column that could hold the value is
    checked (text columns always; numeric columns only when the value itself looks numeric). Given together with
    column name(s), only those columns are checked - faster, and exactly what a tester meant by "is this value in
    that column".

Every match names both the column AND the value that produced it, so combining several column names with several
values never leaves it ambiguous which one goes with which - each result row is its own (table, column, value)
fact. One query per table (every candidate column/value OR'd together), never one query per column, so a wide
table does not mean a storm of round trips.
"""
import re

from . import schema
from .executor import QueryError, jsonable, open_readonly

MAX_TABLES_SCANNED = 500          # a safety ceiling so a huge schema cannot run forever
MAX_TERMS = 20                     # at most this many column names, and this many values, in one search
DEFAULT_ROW_LIMIT = 50
IDENT = re.compile(r'^[A-Za-z_][\w$#]*$')

TEXT_HINTS = ('char', 'text', 'clob', 'string', 'uuid', 'enum')
NUMBER_HINTS = ('int', 'numeric', 'decimal', 'number', 'float', 'double', 'real', 'money', 'serial', 'bit')
SKIP_HINTS = ('blob', 'binary', 'raw', 'image', 'bytea', 'json', 'xml', 'geometry', 'geography', 'bfile', 'rowid',
             'cursor', 'ref')


def split_terms(text):
    """A comma-separated box into a clean list, deduplicated, capped at MAX_TERMS."""
    out = []
    for part in (text or '').split(','):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out[:MAX_TERMS]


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


def _ops(ops, n):
    """Exactly n-1 'and'/'or' strings - one for each gap between n terms - defaulting any missing/odd entry to 'or'."""
    need = max(n - 1, 0)
    out = ['and' if str(o).lower() == 'and' else 'or' for o in (ops or [])][:need]
    out += ['or'] * (need - len(out))
    return out


def _fold(bools, ops):
    """Left-to-right boolean fold: bools[0] <ops[0]> bools[1] <ops[1]> bools[2] ... - lets each gap between terms
    carry its own AND/OR, e.g. (user_id OR id) AND legal_name, not one single mode for the whole list."""
    if not bools:
        return False
    result = bools[0]
    for i, op in enumerate(ops):
        nxt = bools[i + 1]
        result = (result and nxt) if op == 'and' else (result or nxt)
    return result


def _value_forms(values):
    """[(text, number_or_None)] - the text form (always compared against text columns) and the numeric form (only
    present, and only compared against numeric columns, when the value itself looks numeric)."""
    out = []
    for v in values or []:
        text = str(v).strip()
        if text:
            out.append((text, _as_number(text) if _looks_numeric(text) else None))
    return out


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


def _candidate_columns(table, column_filter):
    """[(name, dtype, kind)] worth looking at: every column restricted to `column_filter` (case-insensitive exact
    names) when given, else every column of the table - always skipping a type _kind() cannot compare safely."""
    wanted = {n.lower() for n in column_filter} if column_filter else None
    out = []
    for col, dtype in table['columns']:
        if wanted is not None and col.lower() not in wanted:
            continue
        if not IDENT.match(col):
            continue
        kind = _kind(dtype)
        if kind:
            out.append((col, dtype, kind))
    return out


def _search_table(cur, db_type, schema_name, table_name, candidate, value_forms, full_row, row_limit,
                  all_columns=None, value_ops=None):
    """One query against one table. candidate: [(col, dtype, kind)] - what is compared against value_forms.
    all_columns: every real column of the table ([(name, dtype)]); when full_row is True these are all selected
    too, so "the whole row" really is the whole row, not just the column(s) the search was restricted to.
    value_ops: one 'and'/'or' per gap between value_forms (see _fold) - a row's matches are kept only when that
    one row, by itself, satisfies the resulting boolean (not necessarily all values in the same column).
    Returns [{column, type, value, row?}] - one entry per (column, value) pair actually found, never more than
    once each."""
    if not IDENT.match(table_name) or (schema_name and not IDENT.match(schema_name)):
        return []
    conds, params = [], []
    for col, dtype, kind in candidate:
        qcol = _quote(db_type, col)
        for text, num in value_forms:
            if kind == 'number':
                if num is None:
                    continue
                conds.append(f'{qcol} = {_ph(db_type, len(params))}')
                params.append(num)
            else:
                conds.append(f'UPPER({qcol}) = UPPER({_ph(db_type, len(params))})')
                params.append(text)
    if not conds:
        return []
    select_cols = [c for c, _, _ in candidate]
    if full_row and all_columns:
        extra = [c for c, _ in all_columns if IDENT.match(c) and c not in select_cols]
        select_cols = select_cols + extra
    cols_sql = ', '.join(_quote(db_type, c) for c in select_cols)
    qualified = _qualified(db_type, schema_name, table_name)
    limit = row_limit if full_row else max(20, len(conds))
    sql = _select_sql(db_type, cols_sql, qualified, ' OR '.join(conds), limit)
    cur.execute(sql, params)
    out, seen = [], set()
    for row in cur.fetchall():
        row_map = dict(zip(select_cols, row))
        row_hits = []                      # [(term_index, column, matched_value)]
        for col, dtype, kind in candidate:
            v = row_map.get(col)
            if v is None:
                continue
            for idx, (text, num) in enumerate(value_forms):
                if kind == 'number':
                    if num is not None and _looks_numeric(v) and _as_number(v) == num:
                        row_hits.append((idx, col, dtype, _as_number(v)))
                elif str(v).strip().upper() == text.upper():
                    row_hits.append((idx, col, dtype, v))
        if not row_hits:
            continue
        hit_idx = {idx for idx, *_ in row_hits}
        bools = [i in hit_idx for i in range(len(value_forms))]
        if not _fold(bools, _ops(value_ops, len(value_forms))):
            continue                       # this row does not satisfy the requested AND/OR chain - skip it entirely
        for _, col, dtype, matched in row_hits:
            key = (col, str(matched))
            if key in seen:
                continue
            seen.add(key)
            entry = {'column': col, 'type': dtype, 'value': jsonable(matched)}
            if full_row:
                entry['row'] = {k: jsonable(x) for k, x in row_map.items()}
            out.append(entry)
    return out


def _table_qualifies(table_cols_lower_set, columns, column_ops):
    """Whether a table's columns satisfy the requested AND/OR chain over `columns` (see _fold)."""
    if not columns:
        return True
    bools = [name.lower() in table_cols_lower_set for name in columns]
    return _fold(bools, _ops(column_ops, len(columns)))


def find(connections, columns=None, values=None, full_row=False, row_limit=DEFAULT_ROW_LIMIT,
        column_ops=None, value_ops=None):
    """[{connection_id, connection, schema, table, column, type, value?, row?}] across `connections`.
    - columns: column names (case-insensitive) to restrict the search to; empty/None = every column.
      column_ops: one 'and'/'or' per gap between `columns` (see _fold) - a table qualifies only when its columns
      satisfy that chain, e.g. columns=['user_id', 'id', 'legal_name'], column_ops=['or', 'and'] means a table
      must have ('user_id' OR 'id') AND 'legal_name'. Given with no values, this is a pure schema lookup, no
      data is read at all.
    - values: values to look for in the data; empty/None means a pure schema lookup (no 'value'/'row' in the
      result - which tables have these `columns`?).
      value_ops: one 'and'/'or' per gap between `values` (see _fold) - a match is reported only from a row that,
      by itself, satisfies that chain somewhere in it (not necessarily all in the same column) - e.g. a row
      where one column is "baignova" and another is "faraz".
    At least one of columns/values must be given. A connection that cannot be read is reported as one result with
    an 'error' key instead of aborting the search, or being silently dropped."""
    columns = [c for c in (columns or []) if c and c.strip()]
    value_forms = _value_forms(values)
    if not columns and not value_forms:
        return []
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

        if not value_forms:                       # a pure schema lookup: no data is read at all
            wanted = {n.lower() for n in columns}
            for t in tables:
                table_cols = {col.lower(): (col, dtype) for col, dtype in t['columns']}
                if not _table_qualifies(set(table_cols), columns, column_ops):
                    continue
                for name in (wanted & set(table_cols)):
                    col, dtype = table_cols[name]
                    results.append({'connection_id': c.pk, 'connection': c.name, 'schema': t['schema'],
                                    'table': t['name'], 'column': col, 'type': dtype})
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
                if columns:
                    table_names = {col.lower() for col, _ in t['columns']}
                    if not _table_qualifies(table_names, columns, column_ops):
                        continue
                candidate = _candidate_columns(t, columns or None)
                if not candidate:
                    continue
                scanned += 1
                try:
                    matches = _search_table(cur, c.db_type, t['schema'], t['name'], candidate, value_forms,
                                            full_row, row_limit, all_columns=t['columns'], value_ops=value_ops)
                except Exception:
                    continue           # a single odd table (permissions, exotic type...) never aborts the search
                for m in matches:
                    results.append({'connection_id': c.pk, 'connection': c.name, 'schema': t['schema'],
                                    'table': t['name'], **m})
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            conn.close()
    return results
