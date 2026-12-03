"""Database-side capture for the Query Manager.

A normal connection cannot see every statement an application runs, so each database gets an adapter that reads the
statistics that database keeps:

  Oracle      V$SQL                                  (needs SELECT on V$SQL; aggregated counters -> "delta" events)
  PostgreSQL  pg_stat_statements, else pg_stat_activity   (extension needed; activity fallback only samples running SQL)
  MySQL/MariaDB  performance_schema.events_statements_history_long   (individual statements; consumer must be enabled)
  SQL Server  sys.dm_exec_query_stats                (needs VIEW SERVER STATE; aggregated counters -> "delta" events)

Every event says how reliable it is (`precision`): individual (one statement), delta (the counters moved by N
executions between two polls) or sample (a statement seen running at that instant). SQL text is stored redacted:
string and number literals become ?, so values never reach the Query Manager history.
"""
import re
import time

from .executor import open_readonly

POLL_SECONDS = 1.0
MAX_SQL = 4000
NOISE = re.compile(r"(\bg?v\$\w+|pg_stat_statements|pg_stat_activity|performance_schema|dm_exec_|information_schema|"
                   r"pg_catalog|baignova-qm|\bpg_(?:class|namespace|type|attribute)\b)", re.I)
LITERAL = re.compile(r"'(?:[^']|'')*'")
NUMBER = re.compile(r"(?<![\w.$:#@])\d+(?:\.\d+)?(?![\w.])")
TABLE_AFTER = re.compile(r'\b(?:from|join|into|update|merge\s+into|delete\s+from|truncate\s+table)\s+([A-Za-z_][\w$#."]*)', re.I)
ORACLE_SYSTEM = ("SYS", "SYSTEM", "XDB", "MDSYS", "CTXSYS", "ORDSYS", "OUTLN", "DBSNMP", "APPQOSSYS", "WMSYS",
                 "LBACSYS", "GSMADMIN_INTERNAL", "AUDSYS", "OJVMSYS", "DVSYS", "ORDDATA")


def redact(sql):
    """The statement without its literal values, on one line."""
    text = LITERAL.sub("'?'", sql or '')
    text = NUMBER.sub('?', text)
    return ' '.join(text.split())[:MAX_SQL]


OPS = {'Select': 'SELECT', 'Union': 'SELECT', 'Subquery': 'SELECT', 'Insert': 'INSERT', 'Update': 'UPDATE',
       'Delete': 'DELETE', 'Merge': 'MERGE', 'Create': 'DDL', 'Alter': 'DDL', 'Drop': 'DDL', 'TruncateTable': 'DDL'}


def _regex_classify(sql):
    words = (sql or '').strip().split(None, 1)
    first = words[0].upper().lstrip('(') if words else ''
    op = {'WITH': 'SELECT', 'BEGIN': 'PLSQL', 'DECLARE': 'PLSQL', 'CALL': 'PLSQL', 'EXEC': 'PLSQL', 'EXECUTE': 'PLSQL',
          'CREATE': 'DDL', 'ALTER': 'DDL', 'DROP': 'DDL', 'TRUNCATE': 'DDL'}.get(first, first or 'OTHER')
    tables = []
    for t in TABLE_AFTER.findall(sql or ''):
        name = t.replace('"', '').rstrip('.').upper()
        if name and name not in tables and name not in ('DUAL', 'SELECT'):
            tables.append(name)
    return op, tables[:12]


def _glot_classify(sql, dialect):
    """(operation, [tables]) from a real SQL parse; None when the text is not plain parseable SQL."""
    import sqlglot
    from sqlglot import exp
    tree = sqlglot.parse_one(sql, read=dialect)
    if tree is None or isinstance(tree, exp.Command):
        return None
    op = OPS.get(type(tree).__name__)
    if op is None:
        return None
    ctes = {c.alias_or_name.upper() for c in tree.find_all(exp.CTE)}
    tables = []
    for t in tree.find_all(exp.Table):
        if not t.name or (t.name.upper() in ctes and not t.args.get('db')):
            continue
        name = '.'.join(part for part in (t.args['db'].name if t.args.get('db') else '', t.name) if part).upper()
        if name not in tables and name != 'DUAL':
            tables.append(name)
    return op, tables[:12]


def classify(sql, dialect=None):
    """(operation, [tables]) of a statement. Uses a SQL parser (sqlglot), and the simple word scan when the
    statement cannot be parsed (PL/SQL blocks, vendor syntax)."""
    try:
        got = _glot_classify(sql or '', dialect)
    except Exception:
        got = None
    return got if got is not None else _regex_classify(sql)


def make_event(sql, executions, ms, rows, source, precision, schema='', extra=None, dialect=None):
    op, tables = classify(sql, dialect)
    event = {'sql': redact(sql), 'op': op, 'tables': tables, 'executions': max(int(executions), 1),
             'ms': round(float(ms), 2), 'rows': None if rows is None else int(rows), 'source': source,
             'precision': precision, 'schema': schema or ''}
    if extra:
        event.update(extra)
    return event


class Poller:
    """Base class: poll() returns the statements that ran since the previous poll."""
    source = ''
    dialect = None                       # sqlglot dialect used to read this engine's SQL

    def __init__(self, connection_record, watch_user=''):
        self.c = connection_record
        self.watch_user = (watch_user or '').strip()
        self.conn = None
        self.seen = {}
        self.warned = False

    # -- engine specific -------------------------------------------------------------------------------------
    def connect(self):
        self.conn = open_readonly(self.c)

    def fetch(self, priming):
        """[{key, sql, executions, ms, rows, schema}] with cumulative counters (or individual statements)."""
        raise NotImplementedError

    precision = 'delta'

    # -- shared ----------------------------------------------------------------------------------------------
    def prime(self):
        """Take the counters as they are now, so only what happens next is reported."""
        for row in self.fetch(priming=True):
            self.seen[row['key']] = (row['executions'], row['ms'], row.get('rows') or 0)

    def poll(self):
        events = []
        for row in self.fetch(priming=False):
            if NOISE.search(row['sql'] or ''):
                continue
            if self.precision == 'delta':
                before = self.seen.get(row['key'], (0, 0.0, 0))
                runs = row['executions'] - before[0]
                self.seen[row['key']] = (row['executions'], row['ms'], row.get('rows') or 0)
                if runs <= 0:
                    continue
                ms = (row['ms'] - before[1]) / runs
                rows = None if row.get('rows') is None else max(row['rows'] - before[2], 0)
                events.append(make_event(row['sql'], runs, ms, rows, self.source, 'delta', row.get('schema', ''),
                                         dialect=self.dialect))
            else:
                if row['key'] in self.seen:
                    continue
                self.seen[row['key']] = (1, 0, 0)
                events.append(make_event(row['sql'], 1, row['ms'], row.get('rows'), self.source, self.precision,
                                         row.get('schema', ''), dialect=self.dialect))
        return events

    def close(self):
        try:
            if self.conn is not None:
                self.conn.rollback()
                self.conn.close()
        except Exception:
            pass

    def query(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(sql, params) if params else cur.execute(sql)
        return cur.fetchall()


class OraclePoller(Poller):
    dialect = 'oracle'
    source = 'V$SQL'

    def connect(self):
        super().connect()
        try:
            self.conn.module = 'baignova-qm'
        except Exception:
            pass

    def fetch(self, priming):
        window = 86400 if priming else 30
        if self.watch_user:
            who, params = 'parsing_schema_name = :2', [window, self.watch_user.upper()]
        else:
            who = 'parsing_schema_name NOT IN (' + ','.join("'" + s + "'" for s in ORACLE_SYSTEM) + ')'
            params = [window]
        rows = self.query(
            'SELECT sql_id, child_number, executions, elapsed_time, rows_processed, parsing_schema_name, sql_text '
            'FROM v$sql WHERE last_active_time >= SYSDATE - :1 / 86400 AND ' + who +
            " AND (module IS NULL OR module <> 'baignova-qm') AND command_type IN (2, 3, 6, 7, 47, 170, 189)", params)
        return [{'key': (r[0], r[1]), 'executions': int(r[2] or 0), 'ms': float(r[3] or 0) / 1000.0,
                 'rows': int(r[4] or 0), 'schema': r[5], 'sql': str(r[6] or '')} for r in rows]


class PostgresPoller(Poller):
    dialect = 'postgres'
    source = 'pg_stat_statements'

    def connect(self):
        super().connect()
        self.mode = 'statements'
        try:
            self.query('SELECT 1 FROM pg_stat_statements LIMIT 1')
        except Exception:
            self.conn.rollback()
            self.mode = 'activity'
            self.source = 'pg_stat_activity'
            self.precision = 'sample'

    def fetch(self, priming):
        if self.mode == 'activity':
            if priming:
                return []
            rows = self.query(
                "SELECT pid::text || '/' || COALESCE(query_start::text, ''), query, usename FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() AND state = 'active'" +
                (" AND usename = %s" if self.watch_user else ''), (self.watch_user,) if self.watch_user else ())
            return [{'key': r[0], 'executions': 1, 'ms': 0.0, 'rows': None, 'schema': r[2], 'sql': str(r[1] or '')}
                    for r in rows]
        who = ' AND u.usename = %s' if self.watch_user else ''
        params = (self.watch_user,) if self.watch_user else ()
        for column in ('total_exec_time', 'total_time'):
            try:
                rows = self.query(
                    f'SELECT s.queryid::text, s.query, s.calls, s.{column}, s.rows, u.usename FROM pg_stat_statements s '
                    'JOIN pg_user u ON u.usesysid = s.userid WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = '
                    'current_database())' + who, params)
                break
            except Exception:
                self.conn.rollback()
        else:
            return []
        return [{'key': r[0], 'executions': int(r[2] or 0), 'ms': float(r[3] or 0), 'rows': int(r[4] or 0),
                 'schema': r[5], 'sql': str(r[1] or '')} for r in rows]


class MySQLPoller(Poller):
    dialect = 'mysql'
    source = 'performance_schema'
    precision = 'individual'

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.last_end = 0

    def fetch(self, priming):
        rows = self.query(
            'SELECT THREAD_ID, EVENT_ID, TIMER_END, TIMER_WAIT, ROWS_SENT, ROWS_AFFECTED, CURRENT_SCHEMA, SQL_TEXT '
            'FROM performance_schema.events_statements_history_long WHERE END_EVENT_ID IS NOT NULL '
            'AND SQL_TEXT IS NOT NULL AND TIMER_END > %s' + (' AND CURRENT_SCHEMA = %s' if self.watch_user else '') +
            ' ORDER BY TIMER_END', (self.last_end,) + ((self.watch_user,) if self.watch_user else ()))
        out = []
        for r in rows:
            self.last_end = max(self.last_end, int(r[2] or 0))
            if priming:
                continue
            out.append({'key': (r[0], r[1]), 'executions': 1, 'ms': float(r[3] or 0) / 1e9, 'rows': int((r[4] or 0) + (r[5] or 0)),
                        'schema': r[6], 'sql': str(r[7] or '')})
        return out


class SqlServerPoller(Poller):
    dialect = 'tsql'
    source = 'sys.dm_exec_query_stats'

    def fetch(self, priming):
        rows = self.query(
            'SELECT CONVERT(varchar(64), qs.sql_handle, 1) + \'/\' + CAST(qs.statement_start_offset AS varchar(20)), '
            'SUBSTRING(st.text, qs.statement_start_offset / 2 + 1, (CASE WHEN qs.statement_end_offset = -1 THEN '
            'DATALENGTH(st.text) ELSE qs.statement_end_offset END - qs.statement_start_offset) / 2 + 1), '
            'qs.execution_count, qs.total_elapsed_time, qs.total_rows, DB_NAME(st.dbid) '
            'FROM sys.dm_exec_query_stats qs CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st '
            'WHERE st.dbid = DB_ID()')
        return [{'key': r[0], 'executions': int(r[2] or 0), 'ms': float(r[3] or 0) / 1000.0, 'rows': int(r[4] or 0),
                 'schema': r[5] or '', 'sql': str(r[1] or '')} for r in rows]


POLLERS = {'oracle': OraclePoller, 'postgresql': PostgresPoller, 'mysql': MySQLPoller, 'mariadb': MySQLPoller,
           'sqlserver': SqlServerPoller}


def poller_for(connection_record, watch_user=''):
    cls = POLLERS.get(connection_record.db_type)
    if cls is None:
        return None
    return cls(connection_record, watch_user)


def hint_for(db_type):
    """What the database needs for capture to work (shown when it does not)."""
    return {
        'oracle': 'The database user needs SELECT on V$SQL (ask the DBA: GRANT SELECT ON V_$SQL TO <user>).',
        'postgresql': 'Enable the pg_stat_statements extension (shared_preload_libraries + CREATE EXTENSION) to see every '
                      'statement; without it only statements running at the moment of a poll are seen.',
        'mysql': 'Enable performance_schema consumer events_statements_history_long and give the user SELECT on '
                 'performance_schema.',
        'mariadb': 'Enable performance_schema consumer events_statements_history_long and give the user SELECT on '
                   'performance_schema.',
        'sqlserver': 'The login needs VIEW SERVER STATE to read sys.dm_exec_query_stats.',
    }.get(db_type, 'This database type is not supported by the Query Manager yet.')


PRIVILEGE_ERRORS = re.compile(r"ORA-00942|ORA-01031|ORA-00980|permission denied|must be superuser|pg_read_all_stats|"
                              r"command denied|VIEW SERVER STATE|does not exist|doesn't exist|access denied|"
                              r"\b(?:1044|1142|1227|1045|229|297)\b", re.I)


def grant_for(c):
    """The statement(s) a DBA runs so this connection's user can be watched; empty when none is known."""
    user = (c.username or '<user>').strip() or '<user>'
    my = (f"GRANT SELECT ON performance_schema.* TO '{user}'@'%';" + '\n' +
          "UPDATE performance_schema.setup_consumers SET ENABLED = 'YES' WHERE NAME = 'events_statements_history_long';")
    return {
        'oracle': f'GRANT SELECT ON SYS.V_$SQL TO {user};',
        'postgresql': 'CREATE EXTENSION IF NOT EXISTS pg_stat_statements;\n' + f'GRANT pg_read_all_stats TO {user};',
        'mysql': my,
        'mariadb': my,
        'sqlserver': f'GRANT VIEW SERVER STATE TO [{user}];',
    }.get(c.db_type, '')


def describe_failure(c, exc):
    """(short message, grant to copy) for a poller that could not read the database's query activity."""
    raw = str(exc)
    if PRIVILEGE_ERRORS.search(raw):
        who = c.username or 'The database user'
        return f'"{c.name}": {who} cannot read the query activity. Ask the DBA to run:', grant_for(c)
    first = ' '.join(raw.split())[:140]
    return f'"{c.name}": could not read query activity ({type(exc).__name__}: {first}).', ''


def now_ms():
    return int(time.time() * 1000)
