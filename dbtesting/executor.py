"""Run SQL on a configured database. A connection is Read & Write by default; a connection set to "Read only" accepts
SELECT statements only (guard + read-only session). Who may use which connection is a separate rights module.
Passwords are read from the connection record only to open the connection; they are never put in results or logs."""
import datetime
import decimal
import re
import time
import uuid

from . import audit, connect, policy
from .guard import NotReadOnly
from .policy import NeedsConfirmation
from .models import DB_TYPES

MAX_ROWS = 500
QUERY_TIMEOUT = 30
PLSQL_START = re.compile(r'^\s*(begin|declare|create\s+(or\s+replace\s+)?(editionable\s+)?(procedure|function|package|'
                         r'trigger|type))\b', re.I)
QUERY_START = re.compile(r'^\s*[(]*\s*(select|with|show|explain|describe|desc|values|pragma\s+table_info)\b', re.I)


class QueryError(Exception):
    """A problem a tester can act on (never contains credentials)."""


class PasswordRequired(QueryError):
    """"Save password" is off for this connection and no password was given for this run."""


# A password typed in for one run of a connection whose own password is not saved. Kept only in this server
# process's memory (cleared on restart) and never written to the database - the point of "Save password" being off.
_RUNTIME_PASSWORDS = {}


def set_runtime_password(conn_id, password):
    if password:
        _RUNTIME_PASSWORDS[conn_id] = password
    else:
        _RUNTIME_PASSWORDS.pop(conn_id, None)


def clear_runtime_password(conn_id):
    _RUNTIME_PASSWORDS.pop(conn_id, None)


def effective_password(c):
    return c.password or _RUNTIME_PASSWORDS.get(c.pk, '')


def needs_password(c):
    """True when this connection has no password available (saved or given for this run) but is configured with a
    user name, so the database is almost certain to refuse it. sqlite and file databases never need one."""
    return (c.db_type not in ('sqlite',) and not DB_TYPES.get(c.db_type, {}).get('file')
            and bool(c.username) and not effective_password(c))


def is_query(sql):
    return bool(QUERY_START.match(sql or ''))


def open_conn(c, readonly=False):
    """An open connection of DbConnection `c`. readonly=True also switches the session to read-only where the
    database allows it."""
    t = c.db_type
    opts = c.options or {}
    if t == 'sqlite':
        import sqlite3
        if not c.database:
            raise QueryError('This SQLite connection has no file path.')
        return sqlite3.connect(f'file:{c.database}?mode={"ro" if readonly else "rw"}', uri=True, timeout=QUERY_TIMEOUT)
    if not DB_TYPES.get(t, {}).get('driver'):
        raise QueryError(f'Running queries on {DB_TYPES.get(t, {}).get("label", t)} is not supported yet.')
    if needs_password(c):
        raise PasswordRequired(f'The password for "{c.name}" is not saved ("Save password" is off). '
                               'Enter it to run this (it is kept only for this session, never saved).')
    conn = connect._open(t, c.host, c.port or DB_TYPES[t]['port'], c.database, c.username, effective_password(c), opts)
    cur = conn.cursor()
    try:
        if t == 'postgresql':
            if readonly:
                conn.read_only = True
            cur.execute(f'SET statement_timeout = {QUERY_TIMEOUT * 1000}')
        elif t in ('mysql', 'mariadb'):
            if readonly:
                cur.execute('SET SESSION TRANSACTION READ ONLY')
            if t == 'mysql':
                cur.execute(f'SET SESSION MAX_EXECUTION_TIME = {QUERY_TIMEOUT * 1000}')
        elif t == 'oracle':
            conn.call_timeout = QUERY_TIMEOUT * 1000
            if readonly:
                cur.execute('SET TRANSACTION READ ONLY')
    except Exception:                       # a stricter setting is a bonus; the guard still applies
        pass
    return conn


def open_readonly(c):
    return open_conn(c, readonly=True)


def jsonable(value):
    """Cell value as something the page can show; 16-byte values (Oracle RAW(16), UUID) become UUID text."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) == 16:
            return str(uuid.UUID(bytes=raw))
        return '0x' + raw.hex() if len(raw) <= 64 else f'<{len(raw)} bytes>'
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat(sep=' ') if isinstance(value, datetime.datetime) else value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, 'read'):               # Oracle LOB
        try:
            return jsonable(value.read())
        except Exception:
            return '<LOB>'
    return str(value)


def prepare(c, sql, source='studio', confirm=False):
    """The statement to send, after the policy gate (read-only, production, risky statements)."""
    return policy.authorize(c, sql, source, confirm)


def run_sql(c, sql, limit=MAX_ROWS, user=None, source='studio', confirm=False):
    """Returns {columns, rows, truncated, ms, sql, rowcount, changed}. Raises QueryError / NotReadOnly /
    NeedsConfirmation. A statement that returns no rows is committed and reports how many rows it changed.
    Every attempt is written to the audit log (who, which connection, redacted SQL, outcome)."""
    try:
        statement = prepare(c, sql, source, confirm)
    except (NotReadOnly, NeedsConfirmation) as exc:
        audit.record(c, sql, 'blocked', source, user, str(exc))
        raise
    try:
        result = _execute(c, statement, limit)
    except QueryError as exc:
        audit.record(c, statement, 'error', source, user, str(exc))
        raise
    audit.record(c, statement, 'ok', source, user, '', result['rowcount'] if not result['columns'] else len(result['rows']),
                 result['ms'])
    return result


def _execute(c, statement, limit):
    started = time.time()
    try:
        conn = open_conn(c, readonly=c.read_only)
    except QueryError:
        raise
    except ImportError:
        raise QueryError(f'The Python driver for {c.type_label} is not installed on the server.')
    except Exception as exc:
        raise QueryError(f'Could not connect to "{c.name}": {_short(exc)}')
    changed = False
    try:
        cur = conn.cursor()
        try:
            cur.execute(statement)
            columns = [d[0] for d in (cur.description or [])]
            fetched = cur.fetchmany(limit + 1) if columns else []
            rowcount = cur.rowcount if not columns and cur.rowcount is not None and cur.rowcount >= 0 else 0
            if not columns and not c.read_only:
                conn.commit()
                changed = True
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            raise QueryError(_short(exc))
        truncated = len(fetched) > limit
        rows = [[jsonable(v) for v in row] for row in fetched[:limit]]
    finally:
        try:
            if not changed:
                conn.rollback()
        except Exception:
            pass
        conn.close()
    return {'columns': columns, 'rows': rows, 'truncated': truncated, 'ms': int((time.time() - started) * 1000),
            'sql': statement, 'rowcount': rowcount, 'changed': changed}


run_select = run_sql          # older name, same function


def _short(exc):
    return f'{type(exc).__name__}: {str(exc)[:300]}'


__all__ = ['run_sql', 'run_select', 'QueryError', 'NotReadOnly', 'NeedsConfirmation', 'jsonable', 'is_query']
