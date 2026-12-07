"""The policy gate: one place that decides whether a statement may run on a connection.

Every SQL execution goes through `authorize` (see executor.run_sql), so a rule added here applies to the Studio, Data
Quality and every later feature. The rules, from strictest to loosest:

  1. Data Quality rules (source 'dq') and exports (source 'export') only ever read.
  2. A connection set to "Read only" accepts one SELECT (guard.check_readonly).
  3. A connection of a production environment is read-only unless it was explicitly opened for writing
     (option `opt_prod_write`).
  4. On a read & write connection, statements that can destroy a lot (DROP, TRUNCATE, ALTER, GRANT, REVOKE, and
     UPDATE / DELETE without WHERE) need the tester's confirmation before they run.

Who may use which connection at all is a separate rights module."""
import re

from .guard import NotReadOnly, check_readonly

PRODUCTION = re.compile(r'\b(prod|production|live)\b', re.I)
PLSQL_START = re.compile(r'^\s*(begin|declare|create\s+(or\s+replace\s+)?(editionable\s+)?(procedure|function|package|'
                         r'trigger|type))\b', re.I)
DANGEROUS_FIRST = {'DROP': 'drops an object', 'TRUNCATE': 'removes every row of a table', 'ALTER': 'changes the structure',
                   'GRANT': 'changes who can access data', 'REVOKE': 'changes who can access data'}
DIALECTS = {'oracle': 'oracle', 'postgresql': 'postgres', 'mysql': 'mysql', 'mariadb': 'mysql', 'sqlserver': 'tsql',
            'sqlite': 'sqlite'}


READ_ONLY_SOURCES = ('dq', 'export')          # these only ever read, whatever the connection allows


class NeedsConfirmation(Exception):
    """A risky statement on a connection that may write: ask the tester first, then run again with confirm=True."""


def is_production(connection):
    env = getattr(connection, 'environment', None)
    return bool(env and PRODUCTION.search(env.name or ''))


def effective_read_only(connection):
    """True when only SELECT may run: the connection says so, or it is a production connection nobody opened for writes."""
    if connection.read_only:
        return True
    return is_production(connection) and not (connection.options or {}).get('opt_prod_write')


def risk_of(sql, db_type=None):
    """A short reason when the statement can do a lot of damage, else ''. Reads the SQL with a parser and falls back
    to the first word when the text cannot be parsed."""
    text = (sql or '').strip().rstrip(';')
    if not text or PLSQL_START.match(text):
        return ''
    try:
        import sqlglot
        from sqlglot import exp
        tree = sqlglot.parse_one(text, read=DIALECTS.get(db_type))
        name = type(tree).__name__ if tree is not None else ''
        if name in ('Delete', 'Update'):
            if not tree.args.get('where'):
                return f'{name.upper()} without WHERE changes every row of the table'
            return ''
        if isinstance(tree, exp.Command):
            first = str(tree.this).upper()
        else:
            first = {'Drop': 'DROP', 'TruncateTable': 'TRUNCATE', 'Alter': 'ALTER'}.get(name, '')
    except Exception:
        words = text.split(None, 1)
        first = words[0].upper() if words else ''
        if first in ('DELETE', 'UPDATE') and not re.search(r'\bwhere\b', text, re.I):
            return f'{first} without WHERE changes every row of the table'
    return f'{first} {DANGEROUS_FIRST[first]}' if first in DANGEROUS_FIRST else ''


def authorize(connection, sql, source='studio', confirm=False):
    """The statement to send, or NotReadOnly (not allowed) / NeedsConfirmation (allowed after the tester agrees)."""
    if source in READ_ONLY_SOURCES or effective_read_only(connection):
        try:
            return check_readonly(sql)
        except NotReadOnly as exc:
            if not connection.read_only and is_production(connection):
                raise NotReadOnly(f'"{connection.name}" belongs to a production environment, so it is read-only. {exc}')
            raise
    text = (sql or '').strip()
    if not text:
        raise NotReadOnly('Write a statement first.')
    reason = risk_of(text, connection.db_type)
    if reason and not confirm:
        raise NeedsConfirmation(f'This statement is risky: {reason}. Run it anyway?')
    if PLSQL_START.match(text):
        return text
    return text.rstrip(';').rstrip()
