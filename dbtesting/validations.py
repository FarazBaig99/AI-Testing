"""The Data Validation Rules Engine: turn a rule type + a few fields into the SELECT that finds the bad rows,
instead of a tester writing SQL by hand. Same spec-driven idea as specs.py - the UI renders itself from CATEGORIES
and only this module needs to change to add a rule type."""
from .finder import IDENT, _qualified, _quote


def F(key, label, kind='text', col=6, **kw):
    return dict(key=key, label=label, kind=kind, col=col, **kw)


TABLE = lambda key='table', label='Table', **kw: F(key, label, 'table', required=True, **kw)
COLUMN = lambda key='column', label='Column', table_ref='table', **kw: F(key, label, 'column', required=True, table_ref=table_ref, **kw)

CATEGORIES = [
    {'key': 'range', 'label': 'Range validation (min / max)', 'fields': [
        TABLE(), COLUMN(),
        F('min', 'Minimum (blank = no minimum)', required=False),
        F('max', 'Maximum (blank = no maximum)', required=False)]},
    {'key': 'numeric', 'label': 'Numeric validation (positive / negative / zero)', 'fields': [
        TABLE(), COLUMN(),
        F('rule', 'Every value must be', 'select', options=[
            ['positive', 'Positive (greater than 0)'], ['negative', 'Negative (less than 0)'],
            ['zero', 'Exactly zero'], ['nonzero', 'Never zero']])]},
    {'key': 'duplicate', 'label': 'Duplicate & uniqueness validation', 'fields': [
        TABLE(), F('column', 'Column(s) that must be unique (comma separated for a composite key)', col=12)]},
    {'key': 'exact', 'label': 'Exact value validation', 'fields': [
        TABLE(), COLUMN(), F('value', 'Every row must equal')]},
    {'key': 'enum', 'label': 'Status / enum validation', 'fields': [
        TABLE(), COLUMN(), F('values', 'Allowed values (comma separated)', col=12)]},
    {'key': 'datetime', 'label': 'Date & time validation', 'fields': [
        TABLE(), COLUMN(),
        F('from', 'Earliest allowed (blank = no limit)', required=False),
        F('to', 'Latest allowed (blank = no limit)', required=False)]},
    {'key': 'null', 'label': 'NULL / NOT NULL validation', 'fields': [
        TABLE(), COLUMN(),
        F('require', 'Column must be', 'select', options=[
            ['not_null', 'NOT NULL (a NULL is a violation)'], ['null', 'Always NULL (any value is a violation)']])]},
    {'key': 'format', 'label': 'Format / pattern validation', 'fields': [
        TABLE(), COLUMN(),
        F('pattern', 'LIKE pattern (% = any text, _ = one character)', col=12, placeholder='e.g. 03%________ for a phone number')]},
    {'key': 'count', 'label': 'Record count validation', 'fields': [
        TABLE(), F('where', 'Filter (optional WHERE condition)', required=False, col=12, placeholder='e.g. STATUS = \'Active\''),
        F('op', 'Row count must be', 'select', options=[
            ['eq', 'exactly'], ['gte', 'at least'], ['lte', 'at most'], ['gt', 'more than'], ['lt', 'less than']]),
        F('value', 'Target count', 'number')]},
    {'key': 'referential', 'label': 'Referential integrity validation', 'fields': [
        TABLE('child_table', 'Child table (holds the foreign key)'),
        COLUMN('child_column', 'Child column (foreign key)', table_ref='child_table'),
        TABLE('parent_table', 'Parent table'),
        COLUMN('parent_column', 'Parent column (primary key)', table_ref='parent_table')]},
]
CATEGORY_KEYS = {c['key'] for c in CATEGORIES}
# 'count' needs a target to compare against, not a plain no-rows-means-healthy check (see dq.evaluate).
COUNT_KINDS = {'count'}


class RuleInputError(ValueError):
    pass


def _table(db_type, raw):
    raw = str(raw or '').strip()
    if not raw:
        raise RuleInputError('Choose a table.')
    schema_name, _, table_name = raw.rpartition('.') if '.' in raw else (None, '', raw)
    if not IDENT.match(table_name) or (schema_name and not IDENT.match(schema_name)):
        raise RuleInputError(f'"{raw}" is not a valid table name.')
    return _qualified(db_type, schema_name, table_name)


def _col(db_type, raw):
    raw = str(raw or '').strip()
    if not IDENT.match(raw):
        raise RuleInputError(f'"{raw}" is not a valid column name.')
    return _quote(db_type, raw)


def _split(value):
    parts = value if isinstance(value, list) else str(value or '').split(',')
    return [p for p in (str(x).strip() for x in parts) if p]


def _lit(value):
    text = str(value if value is not None else '').strip()
    try:
        float(text.replace(',', ''))
        return text
    except ValueError:
        return "'" + text.replace("'", "''") + "'"


def _date_lit(db_type, value):
    """A date/time literal that does not depend on the session's NLS_DATE_FORMAT (Oracle) or similar: a plain
    'YYYY-MM-DD[ HH:MI:SS]' string compares correctly against a date/time column on every other engine we support,
    but Oracle needs an explicit TO_DATE or it raises ORA-01843 whenever the default format differs."""
    text = str(value or '').strip().replace("'", "''")
    if db_type == 'oracle':
        fmt = 'YYYY-MM-DD HH24:MI:SS' if ' ' in text else 'YYYY-MM-DD'
        return f"TO_DATE('{text}', '{fmt}')"
    return f"'{text}'"


def build_sql(db_type, kind, params):
    """(sql, None) or (None, error) - the SELECT that returns the violating rows (or, for 'count', the one
    number to compare). `params` is whatever the rule type's own fields collected."""
    params = params or {}
    try:
        if kind == 'range':
            table, col = _table(db_type, params.get('table')), _col(db_type, params.get('column'))
            mn, mx = str(params.get('min') or '').strip(), str(params.get('max') or '').strip()
            if not mn and not mx:
                return None, 'Give a minimum, a maximum, or both.'
            conds = ([f'{col} < {_lit(mn)}'] if mn else []) + ([f'{col} > {_lit(mx)}'] if mx else [])
            return f'SELECT * FROM {table} WHERE {" OR ".join(conds)}', None

        if kind == 'numeric':
            table, col = _table(db_type, params.get('table')), _col(db_type, params.get('column'))
            cond = {'positive': f'{col} <= 0', 'negative': f'{col} >= 0', 'zero': f'{col} <> 0',
                    'nonzero': f'{col} = 0'}.get(params.get('rule'))
            if not cond:
                return None, 'Choose positive, negative, exactly zero or never zero.'
            return f'SELECT * FROM {table} WHERE {cond}', None

        if kind == 'duplicate':
            table = _table(db_type, params.get('table'))
            cols = [_col(db_type, c) for c in _split(params.get('column'))]
            if not cols:
                return None, 'Give at least one column.'
            cols_sql = ', '.join(cols)
            return f'SELECT {cols_sql}, COUNT(*) AS dup_count FROM {table} GROUP BY {cols_sql} HAVING COUNT(*) > 1', None

        if kind == 'exact':
            table, col = _table(db_type, params.get('table')), _col(db_type, params.get('column'))
            if str(params.get('value', '')) == '':
                return None, 'Give the expected value.'
            return f'SELECT * FROM {table} WHERE {col} IS NULL OR {col} <> {_lit(params.get("value"))}', None

        if kind == 'enum':
            table, col = _table(db_type, params.get('table')), _col(db_type, params.get('column'))
            values = _split(params.get('values'))
            if not values:
                return None, 'Give at least one allowed value.'
            return f'SELECT * FROM {table} WHERE {col} NOT IN ({", ".join(_lit(v) for v in values)})', None

        if kind == 'datetime':
            table, col = _table(db_type, params.get('table')), _col(db_type, params.get('column'))
            frm, to = str(params.get('from') or '').strip(), str(params.get('to') or '').strip()
            if not frm and not to:
                return None, 'Give an earliest date, a latest date, or both.'
            conds = ([f'{col} < {_date_lit(db_type, frm)}'] if frm else []) + \
                    ([f'{col} > {_date_lit(db_type, to)}'] if to else [])
            return f'SELECT * FROM {table} WHERE {" OR ".join(conds)}', None

        if kind == 'null':
            table, col = _table(db_type, params.get('table')), _col(db_type, params.get('column'))
            cond = f'{col} IS NULL' if params.get('require', 'not_null') == 'not_null' else f'{col} IS NOT NULL'
            return f'SELECT * FROM {table} WHERE {cond}', None

        if kind == 'format':
            table, col = _table(db_type, params.get('table')), _col(db_type, params.get('column'))
            pattern = str(params.get('pattern') or '').strip()
            if not pattern:
                return None, 'Give a LIKE pattern (use % and _ as wildcards).'
            return f'SELECT * FROM {table} WHERE {col} IS NOT NULL AND {col} NOT LIKE {_lit(pattern)}', None

        if kind == 'count':
            table = _table(db_type, params.get('table'))
            where = str(params.get('where') or '').strip()
            if str(params.get('value', '')) == '':
                return None, 'Give the target count.'
            sql = f'SELECT COUNT(*) FROM {table}'
            return (sql + f' WHERE {where}' if where else sql), None

        if kind == 'referential':
            child, parent = _table(db_type, params.get('child_table')), _table(db_type, params.get('parent_table'))
            ccol, pcol = _col(db_type, params.get('child_column')), _col(db_type, params.get('parent_column'))
            return (f'SELECT c.* FROM {child} c LEFT JOIN {parent} p ON c.{ccol} = p.{pcol} '
                    f'WHERE c.{ccol} IS NOT NULL AND p.{pcol} IS NULL'), None

        return None, 'Unknown rule type.'
    except RuleInputError as exc:
        return None, str(exc)
