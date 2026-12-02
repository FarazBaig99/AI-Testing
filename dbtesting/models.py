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
