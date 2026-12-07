"""Explain plan: how the database would run a SELECT, without running it. Only ever one SELECT (guard), whatever the
connection's access setting, so it is safe on any connection. The attempt is written to the audit log."""
import time

from . import audit
from .executor import QueryError, jsonable, open_conn
from .guard import check_readonly

SUPPORTED = ('oracle', 'postgresql', 'mysql', 'mariadb', 'sqlite')


def explain(c, sql, user=None):
    """{columns, rows, text, ms}. Raises NotReadOnly (not a single SELECT) or QueryError."""
    statement = check_readonly(sql)
    if c.db_type not in SUPPORTED:
        raise QueryError(f'Explain plan is not supported for {c.type_label} yet.')
    started = time.time()
    try:
        # Oracle writes the plan into its temporary PLAN_TABLE, so it cannot use a read-only transaction.
        conn = open_conn(c, readonly=c.db_type != 'oracle')
    except QueryError:
        raise
    except ImportError:
        raise QueryError(f'The Python driver for {c.type_label} is not installed on the server.')
    except Exception as exc:
        raise QueryError(f'Could not connect to "{c.name}": {type(exc).__name__}: {str(exc)[:300]}')
    try:
        cur = conn.cursor()
        try:
            if c.db_type == 'oracle':
                cur.execute('EXPLAIN PLAN FOR ' + statement)
                cur.execute('SELECT plan_table_output FROM TABLE(DBMS_XPLAN.DISPLAY())')
            elif c.db_type == 'sqlite':
                cur.execute('EXPLAIN QUERY PLAN ' + statement)
            else:
                cur.execute('EXPLAIN ' + statement)
            columns = [d[0] for d in (cur.description or [])]
            rows = [[jsonable(v) for v in r] for r in cur.fetchall()]
        except Exception as exc:
            audit.record(c, statement, 'error', 'explain', user, f'{type(exc).__name__}: {str(exc)[:300]}')
            raise QueryError(f'{type(exc).__name__}: {str(exc)[:300]}')
    finally:
        try:
            conn.rollback()                 # drops Oracle's plan rows; nothing is ever committed
        except Exception:
            pass
        conn.close()
    ms = int((time.time() - started) * 1000)
    audit.record(c, statement, 'ok', 'explain', user, '', len(rows), ms)
    text = '\n'.join(' | '.join('' if v is None else str(v) for v in r) for r in rows)
    return {'columns': columns, 'rows': rows, 'text': text, 'ms': ms}
