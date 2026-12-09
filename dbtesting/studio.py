"""The logic of a database step: fill {{variables}}, pick the database, run the SELECT, capture values into project
variables and evaluate the checks. Views and the workflow runner both use run_step()."""
import re

from apitesting.scripting import VAR_RE, dict_to_rows, project_rows, rows_to_dict
from apitesting.models import ProjectVariables

from . import brain, schema
from . import explain as explain_plan
from .executor import (NeedsConfirmation, PasswordRequired, QueryError, is_query, looks_like_several_statements,
                       run_sql, split_statements)
from .guard import NotReadOnly

OPS = [
    ('eq', 'equals'), ('ne', 'does not equal'), ('contains', 'contains'), ('not_contains', 'does not contain'),
    ('gt', 'is greater than'), ('gte', 'is at least'), ('lt', 'is less than'), ('lte', 'is at most'),
    ('is_null', 'is empty (NULL)'), ('not_null', 'is not empty'), ('regex', 'matches pattern'),
    ('rows_eq', 'row count equals'), ('rows_gt', 'row count is more than'),
]
OP_LABEL = dict(OPS)
NO_VALUE_OPS = {'is_null', 'not_null'}
ROW_OPS = {'rows_eq', 'rows_gt'}
SAVE_LIMIT = 10000


def project_values(project):
    """{name: value} of the project's Variables screen (enabled rows)."""
    return rows_to_dict(project_rows(project=project))


def variable_names(sql):
    return list(dict.fromkeys(VAR_RE.findall(sql or '')))


def fill(sql, values, quote=True):
    """Replace {{name}} by its value (single quotes doubled so a value cannot end a string literal).
    Returns (text, missing_names)."""
    missing = []

    def sub(m):
        name = m.group(1)
        if name not in values:
            missing.append(name)
            return m.group(0)
        value = '' if values[name] is None else str(values[name])
        return value.replace("'", "''") if quote else value
    return VAR_RE.sub(sub, sql or ''), list(dict.fromkeys(missing))


def pick_connection(project, connection_id, sql):
    """The DbConnection a step runs on. connection_id empty/'all' = find it from the tables the SQL names."""
    from .models import DbConnection
    pool = list(DbConnection.objects.filter(project=project))
    if connection_id not in (None, '', 'all'):
        found = next((c for c in pool if str(c.pk) == str(connection_id)), None)
        if found is None:
            raise QueryError('That database connection does not exist in this project.')
        return found
    if not pool:
        raise QueryError('Add a database connection first.')
    for c in pool:                                   # load table lists once so tables can be located
        if not schema.tables_of(c) and not c.schema_loaded_at:
            try:
                schema.refresh(c)
            except QueryError:
                pass
    matching, unknown, holders = schema.find_connections(sql, pool)
    if unknown:
        raise QueryError('Table ' + ', '.join(unknown) + ' was not found in any database of this project. '
                         'Check the name, or refresh the table list of the database.')
    if len(matching) == 1:
        return matching[0]
    if len(matching) > 1:
        raise QueryError('These tables exist in more than one database (' + ', '.join(c.name for c in matching) +
                         '). Pick the database for this step.')
    if not holders:
        raise QueryError('Write SCHEMA.TABLE in the query so the Studio can find the database, or pick a database.')
    raise QueryError('This query joins tables that live in different databases. Joining across databases is '
                     'not available yet: pick one database, or save the value from one query as a variable and '
                     'use it in the other.')


def column_index(columns, name):
    for i, c in enumerate(columns):
        if str(c).lower() == str(name or '').lower():
            return i
    return None


def cell(result, column, row):
    """(found, value) of 1-based `row` and `column` (name, or 1-based number) in a run_select result."""
    try:
        row = int(row or 1)
    except (TypeError, ValueError):
        row = 1
    if row < 1 or row > len(result['rows']):
        return False, None
    idx = column_index(result['columns'], column)
    if idx is None and str(column or '').isdigit():
        idx = int(column) - 1 if 0 < int(column) <= len(result['columns']) else None
    if idx is None:
        return False, None
    return True, result['rows'][row - 1][idx]


def _num(v):
    try:
        return float(str(v).replace(',', ''))
    except (TypeError, ValueError):
        return None


def evaluate_check(result, check, values):
    op = check.get('op') or 'eq'
    expected, _ = fill(str(check.get('expected', '')), values, quote=False)
    label = _label(check, expected)
    if op in ROW_OPS:
        actual = len(result['rows'])
        want = _num(expected)
        ok = want is not None and (actual == want if op == 'rows_eq' else actual > want)
        return {'ok': bool(ok), 'label': label, 'actual': actual, 'expected': expected}
    found, actual = cell(result, check.get('column'), check.get('row'))
    if not found:
        return {'ok': False, 'label': label, 'actual': None, 'expected': expected,
                'error': f'Row {check.get("row") or 1} / column "{check.get("column")}" is not in the answer.'}
    text = '' if actual is None else str(actual)
    if op == 'is_null':
        ok = actual is None or text == ''
    elif op == 'not_null':
        ok = actual is not None and text != ''
    elif op in ('gt', 'gte', 'lt', 'lte'):
        a, b = _num(actual), _num(expected)
        ok = a is not None and b is not None and {'gt': a > b, 'gte': a >= b, 'lt': a < b, 'lte': a <= b}[op]
    elif op == 'contains':
        ok = expected.lower() in text.lower()
    elif op == 'not_contains':
        ok = expected.lower() not in text.lower()
    elif op == 'regex':
        try:
            ok = re.search(expected, text) is not None
        except re.error:
            return {'ok': False, 'label': label, 'actual': actual, 'expected': expected, 'error': 'Bad pattern.'}
    else:                                   # eq / ne: numbers compare as numbers, everything else as text
        a, b = _num(actual), _num(expected)
        same = (a == b) if a is not None and b is not None else text == expected
        ok = same if op == 'eq' else not same
    return {'ok': bool(ok), 'label': label, 'actual': actual, 'expected': expected}


def _label(check, expected):
    op = check.get('op') or 'eq'
    what = 'Row count' if op in ROW_OPS else f'{check.get("column")} (row {check.get("row") or 1})'
    tail = '' if op in NO_VALUE_OPS else f' {expected}'
    return f'{what} {OP_LABEL.get(op, op)}{tail}'.replace('Row count row count', 'Row count')


def capture(result, specs):
    """({name: value}, problems) for the variable specs [{name, column, row, keep}]."""
    out, problems = {}, []
    for v in specs or []:
        name = str(v.get('name', '')).strip()
        if not name:
            continue
        found, value = cell(result, v.get('column'), v.get('row'))
        if not found:
            problems.append(f'Variable {name}: row {v.get("row") or 1} / column "{v.get("column")}" is not in the answer.')
            continue
        out[name] = '' if value is None else str(value)[:SAVE_LIMIT]
    return out, problems


def save_to_project(project, values):
    """Write/update these variables on the project's Variables screen."""
    if not values:
        return
    pv = ProjectVariables.for_project(project)
    current = rows_to_dict(pv.variables)
    current.update(values)
    rows = dict_to_rows(current, pv.variables)
    if rows != pv.variables:
        pv.variables = rows
        pv.save(update_fields=['variables'])


def run_step(project, connection_id, sql, variables=None, checks=None, test_values=None, commit=False, user=None,
             confirm=False):
    """Run one database step. commit=False is a trial (nothing is written to the Variables screen).
    Returns a dict with ok, error, result, captured, saved, checks, passed. When the box held more than one
    statement (separated by ';'), each runs in turn and 'statements' lists them; it stops at the first one that
    fails. Variables, checks and Keep only ever look at the last statement that ran - they need one clear answer."""
    out = {'ok': False, 'error': '', 'result': None, 'captured': {}, 'saved': [], 'checks': [], 'database': ''}
    values = dict(project_values(project))
    values.update({k: v for k, v in (test_values or {}).items() if v not in (None, '')})
    filled, missing = fill(sql, values)
    if missing:
        out['error'] = 'No value for ' + ', '.join('{{' + m + '}}' for m in missing) + \
                       '. Add it on the Variables screen, or type a test value.'
        out['missing'] = missing
        return out
    statements = split_statements(filled)
    if not statements:
        out['error'] = 'Write a query first.'
        return out
    conn = None
    try:
        conn = pick_connection(project, connection_id, filled)       # sees every table named across all statements
        out['database'], out['connection_id'] = conn.name, conn.pk
    except (QueryError, NotReadOnly) as exc:
        out['error'] = str(exc)
        return out
    if len(statements) > 1:
        out['statements'], result = [], None
        for i, stmt in enumerate(statements):
            row = {'sql': stmt, 'ok': False, 'result': None, 'error': ''}
            try:
                result = run_sql(conn, stmt, user=user, source='studio', confirm=confirm)
                row['result'], row['ok'] = result, True
            except NeedsConfirmation as exc:
                out['error'] = f'Statement {i + 1} of {len(statements)}: {exc}'
                out['needs_confirm'] = True
                return out
            except (QueryError, NotReadOnly) as exc:
                row['error'] = str(exc)
                out['statements'].append(row)
                out['error'] = f'Statement {i + 1} of {len(statements)} failed: {exc}'
                out['need_password'] = isinstance(exc, PasswordRequired)
                return out
            out['statements'].append(row)
    else:
        try:
            result = run_sql(conn, statements[0], user=user, source='studio', confirm=confirm)
        except NeedsConfirmation as exc:
            out['error'] = str(exc)
            out['needs_confirm'] = True
            return out
        except (QueryError, NotReadOnly) as exc:
            out['error'] = str(exc)
            out['need_password'] = isinstance(exc, PasswordRequired)
            if isinstance(exc, QueryError) and not isinstance(exc, PasswordRequired) and looks_like_several_statements(filled):
                out['error'] += (' This looks like more than one query. Put a ; at the end of each one to run them '
                                "in turn, or select just one and press Ctrl+Enter.")
            return out
    out['result'] = result
    brain.learn(project, conn, statements[-1], result)
    captured, problems = capture(result, variables)
    out['captured'] = captured
    values.update(captured)                 # checks and later steps see the fresh values
    if commit:
        keep = {v['name'].strip(): captured[v['name'].strip()] for v in variables or []
                if v.get('keep') and str(v.get('name', '')).strip() in captured}
        save_to_project(project, keep)
        out['saved'] = sorted(keep)
    out['checks'] = [evaluate_check(result, c, values) for c in checks or []]
    out['problems'] = problems
    out['ok'] = not problems and all(c['ok'] for c in out['checks'])
    out['passed'] = sum(1 for c in out['checks'] if c['ok'])
    return out


def _resolve(project, connection_id, sql, test_values):
    """(connection, filled SQL) for a statement typed in the Studio; raises QueryError with a message to show."""
    values = dict(project_values(project))
    values.update({k: v for k, v in (test_values or {}).items() if v not in (None, '')})
    filled, missing = fill(sql, values)
    if missing:
        raise QueryError('No value for ' + ', '.join('{{' + m + '}}' for m in missing) +
                         '. Add it on the Variables screen, or type a test value.')
    return pick_connection(project, connection_id, filled), filled


def export_rows(project, connection_id, sql, test_values=None, user=None, limit=None):
    """(connection, result) of a query for a file download: the whole answer (up to the export limit), read-only."""
    from .export import EXPORT_LIMIT
    conn, filled = _resolve(project, connection_id, sql, test_values)
    if not is_query(filled):
        raise QueryError('Only a query that returns rows can be exported.')
    return conn, run_sql(conn, filled, limit=limit or EXPORT_LIMIT, user=user, source='export')


def explain_step(project, connection_id, sql, test_values=None, user=None):
    """{ok, error, database, plan} - how the database would run the SELECT (it is not run). Only the first statement
    of the box is explained; a plan is for one statement."""
    out = {'ok': False, 'error': '', 'database': '', 'plan': None}
    conn = None
    try:
        conn, filled = _resolve(project, connection_id, sql, test_values)
        out['database'], out['connection_id'] = conn.name, conn.pk
        statements = split_statements(filled)
        if len(statements) > 1:
            out['note'] = f'The box holds {len(statements)} statements; only the first is explained.'
        out['plan'] = explain_plan.explain(conn, statements[0] if statements else filled, user=user)
        out['ok'] = True
    except (QueryError, NotReadOnly) as exc:
        out['error'] = str(exc)
        out['need_password'] = isinstance(exc, PasswordRequired)
        if conn is not None:
            out['connection_id'] = conn.pk
    return out

