import datetime

from django.contrib.auth.models import User
from django.db import models

from apitesting.models import Environment
from projects.models import Project


def _t(label, port, cats, color, abbr, db_label='Database name', driver='', file=False):
    return {'label': label, 'port': port, 'cats': cats, 'color': color, 'abbr': abbr, 'db_label': db_label,
            'driver': driver, 'file': file, 'native': bool(driver) or file}


# Databases offered in the "Connect to a database" popup. `native` = Test Connection logs in with a real driver;
# the others get a host:port reachability check until their driver is added.
DB_TYPES = {
    'oracle': _t('Oracle', 1521, ['Popular', 'SQL'], '#c74634', 'ORA', 'Service Name / SID', 'oracledb'),
    'db2': _t('Db2 for LUW', 50000, ['Popular', 'SQL'], '#1f70c1', 'DB2'),
    'mariadb': _t('MariaDB', 3306, ['Popular', 'SQL'], '#003545', 'MDB', driver='pymysql'),
    'mysql': _t('MySQL', 3306, ['Popular', 'SQL'], '#00758f', 'MySQL', driver='pymysql'),
    'postgresql': _t('PostgreSQL', 5432, ['Popular', 'SQL'], '#336791', 'PG', driver='psycopg'),
    'sqlserver': _t('SQL Server', 1433, ['Popular', 'SQL'], '#a91d22', 'MSSQL', driver='pymssql'),
    'sqlite': _t('SQLite', 0, ['Popular', 'Embedded', 'Files'], '#0f80cc', 'SQLite', 'Database file path', file=True),
    'h2': _t('H2', 9092, ['Embedded', 'SQL'], '#1b4f9c', 'H2'),
    'firebird': _t('Firebird', 3050, ['SQL'], '#e0431d', 'FB'),
    'sybase': _t('SAP ASE (Sybase)', 5000, ['SQL'], '#0a6ed1', 'ASE'),
    'informix': _t('Informix', 9088, ['SQL'], '#2a6f97', 'IFX'),
    'cockroachdb': _t('CockroachDB', 26257, ['SQL'], '#6933ff', 'CRDB'),
    'teradata': _t('Teradata', 1025, ['Analytical'], '#f37440', 'TD'),
    'saphana': _t('SAP HANA', 30015, ['Analytical'], '#0a6ed1', 'HANA'),
    'snowflake': _t('Snowflake', 443, ['Analytical'], '#29b5e8', 'SNOW'),
    'redshift': _t('Amazon Redshift', 5439, ['Analytical'], '#8c4fff', 'RS'),
    'clickhouse': _t('ClickHouse', 8123, ['Analytical'], '#c9a700', 'CH'),
    'vertica': _t('Vertica', 5433, ['Analytical'], '#0072bc', 'VRT'),
    'mongodb': _t('MongoDB', 27017, ['NoSQL'], '#13aa52', 'MONGO'),
    'redis': _t('Redis', 6379, ['NoSQL'], '#d82c20', 'REDIS'),
    'cassandra': _t('Apache Cassandra', 9042, ['NoSQL'], '#1287b1', 'CASS'),
    'elasticsearch': _t('Elasticsearch', 9200, ['NoSQL', 'Analytical'], '#00a9a5', 'ES'),
}
CATEGORIES = ['All', 'Popular', 'SQL', 'NoSQL', 'Analytical', 'Files', 'Embedded']


class DbConnection(models.Model):
    """A database a project's tests connect to (optionally for one environment)."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='db_connections')
    environment = models.ForeignKey(Environment, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='db_connections')
    name = models.CharField(max_length=100)
    db_type = models.CharField(max_length=20)
    host = models.CharField(max_length=255, blank=True)
    port = models.PositiveIntegerField(null=True, blank=True)
    database = models.CharField(max_length=255, blank=True)
    options = models.JSONField(default=dict, blank=True)       # type-specific settings (opt_* of dbtesting/specs.py)
    username = models.CharField(max_length=255, blank=True)
    password = models.CharField(max_length=255, blank=True)    # plain text for now, like Mail Settings
    schema_cache = models.JSONField(default=dict, blank=True)   # {'tables': [{schema, name, columns: [[name, type]]}]}
    schema_loaded_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=10, blank=True)  # '', 'ok', 'failed'
    last_message = models.CharField(max_length=500, blank=True)
    last_tested_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        unique_together = ('project', 'name')

    def __str__(self):
        return f'{self.name} ({self.type_label})'

    @property
    def read_only(self):
        return (self.options or {}).get('opt_access') == 'read_only'

    @property
    def target(self):
        """Short 'where does it connect' text for lists."""
        o = self.options or {}
        if o.get('opt_conn_type') == 'tns':
            return f"TNS {o.get('opt_tns_alias', '')}"
        if o.get('opt_conn_type') == 'custom':
            return o.get('opt_dsn', '')[:60]
        host = f'{self.host}:{self.port}' if self.host and self.port else self.host
        return f'{host} / {self.database}' if host else self.database

    @property
    def type_label(self):
        return DB_TYPES.get(self.db_type, {}).get('label', self.db_type)


class DbStep(models.Model):
    """One database step: a read-only SELECT, the values it saves into project variables and the checks on its answer.
    `connection` empty means "All databases": the Studio finds which database each SCHEMA.TABLE lives in."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='db_steps')
    connection = models.ForeignKey(DbConnection, on_delete=models.SET_NULL, null=True, blank=True, related_name='steps')
    name = models.CharField(max_length=200, default='Database step')
    sql = models.TextField(blank=True)
    position = models.PositiveIntegerField(default=0)
    # [{name, column, row (default 1), keep}]: keep = write the value into the project Variables when the step runs
    variables = models.JSONField(default=list, blank=True)
    # [{column, row (default 1), op, expected}]
    checks = models.JSONField(default=list, blank=True)
    test_values = models.JSONField(default=dict, blank=True)     # values tried in "Run query" for {{variables}}
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']

    def __str__(self):
        return self.name


class DqRule(models.Model):
    """A saved Data Quality query. Its SQL finds bad data (e.g. SELECT ... WHERE amount < 0); `expect` says what a
    healthy answer looks like. It runs on a schedule and every run is kept in DqRun."""
    EXPECT = [('no_rows', 'Returns no rows (every row found is a violation)'),
              ('has_rows', 'Returns at least one row (no data = violation)'),
              ('zero', 'First value is 0 (a violation count)'),
              ('count', 'Row count compares to a target (see the rule\'s own fields)')]
    SEVERITY = [('low', 'Low'), ('medium', 'Medium'), ('high', 'High'), ('critical', 'Critical')]
    SCHEDULE = [('manual', 'Manual only'), ('hourly', 'Every hour'), ('daily', 'Every day')]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='dq_rules')
    connection = models.ForeignKey(DbConnection, on_delete=models.CASCADE, related_name='dq_rules')
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    sql = models.TextField()
    kind = models.CharField(max_length=12, default='sql')      # 'sql' or one of validations.CATEGORIES's keys
    params = models.JSONField(default=dict, blank=True)         # the rule type's own fields, for 'kind' != 'sql'
    expect = models.CharField(max_length=10, choices=EXPECT, default='no_rows')
    severity = models.CharField(max_length=10, choices=SEVERITY, default='medium')
    schedule = models.CharField(max_length=10, choices=SCHEDULE, default='daily')
    run_at = models.TimeField(default=datetime.time(6, 0))
    enabled = models.BooleanField(default=True)
    notify_emails = models.TextField(blank=True)
    source_key = models.CharField(max_length=200, blank=True)     # set when created from a Brain suggestion
    last_status = models.CharField(max_length=10, blank=True)     # pass / fail / error
    last_run_at = models.DateTimeField(null=True, blank=True)
    next_run_at = models.DateTimeField(null=True, blank=True)
    last_violations = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        unique_together = ('project', 'name')

    def __str__(self):
        return self.name


class DqRun(models.Model):
    rule = models.ForeignKey(DqRule, on_delete=models.CASCADE, related_name='runs')
    status = models.CharField(max_length=10)                      # pass / fail / error
    violations = models.PositiveIntegerField(default=0)
    columns = models.JSONField(default=list, blank=True)
    sample = models.JSONField(default=list, blank=True)           # first rows of the answer
    truncated = models.BooleanField(default=False)
    error = models.CharField(max_length=500, blank=True)
    ms = models.PositiveIntegerField(default=0)
    trigger = models.CharField(max_length=10, default='manual')   # manual / schedule
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


class DbTableKnowledge(models.Model):
    """What the Brain has learned about one table from the queries people ran (see brain.py)."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='db_knowledge')
    connection = models.ForeignKey(DbConnection, on_delete=models.CASCADE, related_name='knowledge')
    schema_name = models.CharField(max_length=200, blank=True)
    table_name = models.CharField(max_length=200)
    query_count = models.PositiveIntegerField(default=0)
    last_used_at = models.DateTimeField(null=True, blank=True)
    columns = models.JSONField(default=dict, blank=True)   # {COL: {n, nulls, min, max, numeric, distinct[], dup}}

    class Meta:
        unique_together = ('connection', 'schema_name', 'table_name')
        ordering = ['-query_count']


class QmSession(models.Model):
    """One Query Manager session: a browser used on the application while the database is watched."""
    STATUS = [('starting', 'Starting'), ('running', 'Running'), ('stopped', 'Stopped'), ('error', 'Error')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='qm_sessions')
    connection = models.ForeignKey(DbConnection, on_delete=models.CASCADE, null=True, blank=True,
                                   related_name='qm_sessions')      # empty = All databases of the project
    name = models.CharField(max_length=200, blank=True)
    app_url = models.CharField(max_length=500)
    watch_user = models.CharField(max_length=200, blank=True)     # application DB user/schema to watch (optional)
    slow_ms = models.PositiveIntegerField(default=1000)
    use_profile = models.BooleanField(default=False)   # open the tester's own Chrome profile (its logins, extensions, VPN helper)
    status = models.CharField(max_length=10, choices=STATUS, default='starting')
    error = models.CharField(max_length=500, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at', '-id']


class QmEvent(models.Model):
    """Something that happened during a session: a UI action, an API request or a database statement."""
    session = models.ForeignKey(QmSession, on_delete=models.CASCADE, related_name='events')
    kind = models.CharField(max_length=10)                        # ui / api / sql / info
    at = models.DateTimeField()
    data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['id']
        indexes = [models.Index(fields=['session', 'id'])]


class AuditLog(models.Model):
    """One statement sent (or refused) to a database. SQL literals are hidden; written by the executor."""
    OUTCOMES = [('ok', 'ok'), ('blocked', 'blocked'), ('error', 'error')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='db_audit')
    connection = models.ForeignKey(DbConnection, on_delete=models.SET_NULL, null=True, blank=True, related_name='audit')
    connection_name = models.CharField(max_length=100, blank=True)      # kept even if the connection is deleted
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    username = models.CharField(max_length=150, blank=True)
    source = models.CharField(max_length=20, default='studio')          # studio | dq | ...
    operation = models.CharField(max_length=20, blank=True)
    sql_text = models.TextField(blank=True)
    outcome = models.CharField(max_length=10, choices=OUTCOMES)
    reason = models.CharField(max_length=500, blank=True)
    rows = models.IntegerField(null=True, blank=True)
    ms = models.IntegerField(null=True, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-at', '-id']

