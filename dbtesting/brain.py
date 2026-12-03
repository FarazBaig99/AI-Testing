"""The Database Testing "brain": a rule-based learner (no model call, nothing leaves the server). It watches the
queries people run, remembers which tables and columns they look at and what values those columns hold, and uses that
to (a) suggest Data Quality rules and (b) explain a failing rule in plain words.

It only ever stores column statistics and a few sample values from results people already saw on screen."""
import re
from collections import Counter

from django.utils import timezone

from . import schema
from .models import DbTableKnowledge

MAX_DISTINCT = 25
MONEY_WORDS = re.compile(r'(amount|price|total|balance|qty|quantity|fee|cost|salary|charge|tax|discount|payment|paid|rate|weight)', re.I)
ID_WORDS = re.compile(r'(^id$|_id$|id$|code$|number$|no$|ref|uuid|guid)', re.I)
STATUS_WORDS = re.compile(r'(status|state|type|flag|kind|category|stage)', re.I)


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _is_numeric_column(values):
    seen = [v for v in values if v is not None and v != '']
    return bool(seen) and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in seen)


def _owner_of(column, tables, connection_tables):
    """Which of the referenced tables does `column` belong to (using the loaded table lists)?"""
    for schema_name, table in tables:
        for t in connection_tables:
            if t['name'].lower() == table.lower() and (not schema_name or t['schema'].lower() == schema_name.lower()):
                if any(c[0].lower() == column.lower() for c in t['columns']):
                    return t['schema'], t['name']
    if len(tables) == 1:
        s, t = tables[0]
        return s or '', t
    return None


def learn(project, connection, sql, result):
    """Remember what this answer shows. Never raises: learning must not break a run."""
    try:
        _learn(project, connection, sql, result)
    except Exception:
        pass


def _learn(project, connection, sql, result):
    tables = [(s, t) for s, t in schema.referenced_tables(sql)]
    if not tables or not result or not result.get('columns'):
        return
    known = schema.tables_of(connection)
    touched = {}
    for s, t in tables:
        match = next((x for x in known if x['name'].lower() == t.lower() and (not s or x['schema'].lower() == s.lower())), None)
        key = (match['schema'] if match else (s or ''), match['name'] if match else t)
        touched[key] = True
    now = timezone.now()
    records = {}
    for key in touched:
        rec, _ = DbTableKnowledge.objects.get_or_create(project=project, connection=connection, schema_name=key[0],
                                                       table_name=key[1])
        rec.query_count += 1
        rec.last_used_at = now
        records[key] = rec
    for ci, column in enumerate(result['columns']):
        owner = _owner_of(column, tables, known)
        if owner is None or owner not in records:
            continue
        rec = records[owner]
        values = [row[ci] for row in result['rows']]
        info = rec.columns.setdefault(str(column).upper(), {'n': 0, 'nulls': 0, 'numeric': False, 'min': None,
                                                           'max': None, 'distinct': [], 'dup': False})
        info['n'] += len(values)
        info['nulls'] += sum(1 for v in values if v is None or v == '')
        nonnull = [v for v in values if v is not None and v != '']
        if _is_numeric_column(nonnull):
            info['numeric'] = True
            nums = [_num(v) for v in nonnull]
            info['min'] = min(nums + ([info['min']] if info['min'] is not None else []))
            info['max'] = max(nums + ([info['max']] if info['max'] is not None else []))
        if info['distinct'] is not None:
            merged = list(dict.fromkeys(info['distinct'] + [str(v) for v in nonnull[:200]]))
            info['distinct'] = merged if len(merged) <= MAX_DISTINCT else None      # None = many different values
        if len(nonnull) > 1 and len(set(map(str, nonnull))) < len(nonnull):
            info['dup'] = True
    for rec in records.values():
        rec.save()


def _qualified(rec):
    return f'{rec.schema_name}.{rec.table_name}' if rec.schema_name and rec.connection.db_type != 'sqlite' else rec.table_name


def suggestions(project):
    """[{key, title, why, table, column, sql, severity, connection}] - Data Quality rules worth having."""
    from .models import DqRule
    rules = list(DqRule.objects.filter(project=project).values_list('source_key', 'sql'))
    have = {k for k, _ in rules}
    have_sql = {' '.join(sql.lower().split()) for _, sql in rules}
    out = []
    for rec in DbTableKnowledge.objects.filter(project=project).select_related('connection'):
        table = _qualified(rec)
        for col, info in rec.columns.items():
            base = f'{rec.connection_id}:{table}.{col}'
            if info['numeric'] and MONEY_WORDS.search(col):
                key = base + ':negative'
                bad = info['min'] is not None and info['min'] < 0
                if bad or rec.query_count >= 2:
                    out.append({'key': key, 'title': f'{col} must not be negative', 'table': table, 'column': col,
                                'severity': 'high' if bad else 'medium',
                                'why': (f'{col} showed a value of {info["min"]:g} in {table}: negative amounts are usually a data error.'
                                        if bad else f'You keep looking at {col} in {table}; no negative value seen yet, a rule keeps it that way.'),
                                'sql': f'SELECT * FROM {table} WHERE {col} < 0', 'expect': 'no_rows'})
            if info['nulls'] and info['n'] and 0 < info['nulls'] / info['n'] < 0.5 and rec.query_count >= 2:
                out.append({'key': base + ':null', 'title': f'{col} should not be empty', 'table': table, 'column': col,
                            'severity': 'medium',
                            'why': f'{info["nulls"]} of {info["n"]} values of {col} in {table} were empty in the rows you looked at.',
                            'sql': f'SELECT * FROM {table} WHERE {col} IS NULL', 'expect': 'no_rows'})
            if info['dup'] and ID_WORDS.search(col):
                out.append({'key': base + ':dup', 'title': f'{col} must be unique', 'table': table, 'column': col,
                            'severity': 'high',
                            'why': f'The same {col} appeared more than once in {table}.',
                            'sql': f'SELECT {col}, COUNT(*) AS times FROM {table} GROUP BY {col} HAVING COUNT(*) > 1',
                            'expect': 'no_rows'})
            vals = info['distinct']
            if vals and 1 < len(vals) <= 10 and info['n'] >= 10 and STATUS_WORDS.search(col) and not info['numeric']:
                listed = ', '.join("'" + v.replace("'", "''") + "'" for v in vals)
                out.append({'key': base + ':values', 'title': f'{col} must be one of the known values', 'table': table,
                            'column': col, 'severity': 'medium',
                            'why': f'{col} in {table} has only these values so far: {", ".join(vals)}. Anything else is new and worth a look.',
                            'sql': f'SELECT * FROM {table} WHERE {col} NOT IN ({listed})', 'expect': 'no_rows'})
    for s in out:
        s['connection'] = int(s['key'].split(':', 1)[0])
    return [s for s in out if s['key'] not in have and ' '.join(s['sql'].lower().split()) not in have_sql]


def profile(project):
    """What the brain currently knows, for the page."""
    recs = list(DbTableKnowledge.objects.filter(project=project).select_related('connection')[:8])
    tables = [{'table': _qualified(r), 'database': r.connection.name, 'queries': r.query_count,
               'columns': len(r.columns), 'last_used': r.last_used_at.isoformat() if r.last_used_at else None}
              for r in recs]
    total = DbTableKnowledge.objects.filter(project=project).count()
    return {'tables_known': total, 'top_tables': tables}


def explain_run(rule, run):
    """Plain-language reading of one DqRun: what is wrong, where, and how it has been trending."""
    lines = []
    if run.status == 'error':
        return [f'The rule could not run: {run.error}']
    if run.status == 'pass':
        lines.append('No violation found in this run.')
        prev_fail = rule.runs.filter(status='fail').exclude(pk=run.pk).first()
        if prev_fail:
            lines.append(f'It last failed on {timezone.localtime(prev_fail.created_at):%d %b %Y %H:%M} with {prev_fail.violations} violation(s).')
        return lines
    tables = [f'{s}.{t}' if s else t for s, t in schema.referenced_tables(rule.sql)]
    lines.append(f'{run.violations}{"+" if run.truncated else ""} row(s) break this rule' +
                 (f' (table {", ".join(dict.fromkeys(tables))})' if tables else '') + '.')
    if rule.expect == 'has_rows':
        lines.append('The query returned no data at all, so whatever should be loaded here is missing or empty.')
    for ci, col in enumerate(run.columns):
        values = [row[ci] for row in run.sample if ci < len(row)]
        nonnull = [v for v in values if v is not None]
        if not nonnull:
            continue
        if _is_numeric_column(nonnull):
            nums = [_num(v) for v in nonnull]
            lines.append(f'{col}: values between {min(nums):g} and {max(nums):g}' +
                         (' (all negative)' if max(nums) < 0 else ' (some negative)' if min(nums) < 0 else '') + '.')
        else:
            top = Counter(map(str, nonnull)).most_common(3)
            if len(set(map(str, nonnull))) == 1:
                lines.append(f'{col}: always "{top[0][0]}" in the rows shown.')
            elif len(set(map(str, nonnull))) <= 5:
                lines.append(f'{col}: ' + ', '.join(f'"{v}" x{n}' for v, n in top) + '.')
    history = list(rule.runs.order_by('-created_at')[:10])
    fails = [r for r in history if r.status == 'fail']
    if len(history) > 1:
        older = next((r for r in history[1:] if r.status in ('pass', 'fail')), None)
        if older is not None:
            if older.status == 'pass':
                lines.append('This is new: the previous run was clean.')
            elif run.violations > older.violations:
                lines.append(f'It is getting worse: {older.violations} before, {run.violations} now.')
            elif run.violations < older.violations:
                lines.append(f'It is improving: {older.violations} before, {run.violations} now.')
            else:
                lines.append('Same number of violations as the previous run.')
        lines.append(f'{len(fails)} of the last {len(history)} runs failed.')
    return lines
