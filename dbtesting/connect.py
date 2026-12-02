"""Open a real connection to a user-configured database and run a trivial query. Drivers are imported lazily so a
missing driver gives a clear message instead of breaking the app."""
import os
import socket
import time

from .models import DB_TYPES

TIMEOUT = 8
PING = {'oracle': 'SELECT 1 FROM DUAL'}


def test_connection(db_type, host, port, database, username, password, opts=None):
    """Returns (ok, message). Never raises."""
    if db_type not in DB_TYPES:
        return False, 'Choose a database type.'
    opts = opts or {}
    started = time.time()
    try:
        if DB_TYPES[db_type]['file'] and db_type != 'sqlite':
            return os.path.isfile(database or ''), ('File found.' if os.path.isfile(database or '') else f'File not found: {database}')
        if db_type == 'sqlite':
            import sqlite3
            if not database:
                return False, 'Enter the database file path.'
            if not os.path.isfile(database):
                return False, f'File not found: {database}'
            conn = sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=TIMEOUT)
            conn.execute('SELECT 1').fetchone()
            conn.close()
            return True, f'Connected to the SQLite file in {int((time.time() - started) * 1000)} ms.'
        by_host = not (db_type == 'oracle' and opts.get('opt_conn_type') in ('tns', 'custom'))
        if by_host:
            if not host:
                return False, 'Enter the host.'
            port = int(port or DB_TYPES[db_type]['port'])
            try:
                socket.create_connection((host, port), timeout=TIMEOUT).close()
            except OSError as exc:
                return False, f'Cannot reach {host}:{port} ({exc.strerror or exc}). Check host, port and network/VPN.'
        if not DB_TYPES[db_type]['native']:
            return True, (f'{host}:{port} is reachable. A full login check for {DB_TYPES[db_type]["label"]} '
                          'is not available yet; the settings are saved as entered.')
        conn = _open(db_type, host, port, database, username, password, opts)
        try:
            cur = conn.cursor()
            cur.execute(PING.get(db_type, 'SELECT 1'))
            cur.fetchall()
            version = _version(db_type, cur)
        finally:
            conn.close()
        ms = int((time.time() - started) * 1000)
        where = f' at {host}:{port}' if by_host else ''
        return True, f'Connected to {DB_TYPES[db_type]["label"]}{where} in {ms} ms.' + (f' {version}' if version else '')
    except ImportError:
        pkg = DB_TYPES[db_type]['driver']
        return False, f'The Python driver "{pkg}" is not installed on the server (pip install {pkg}).'
    except Exception as exc:                      # driver errors differ per database; show the message
        return False, f'{type(exc).__name__}: {str(exc)[:300]}'


def _open(db_type, host, port, database, username, password, opts):
    if db_type in ('mysql', 'mariadb'):
        import pymysql
        ssl = {'check_hostname': False} if opts.get('opt_ssl') else None
        return pymysql.connect(host=host, port=port, user=username, password=password, database=database or None,
                               connect_timeout=TIMEOUT, ssl=ssl)
    if db_type == 'postgresql':
        import psycopg
        return psycopg.connect(host=host, port=port, user=username, password=password, dbname=database or 'postgres',
                               connect_timeout=TIMEOUT, sslmode=opts.get('opt_sslmode') or 'prefer')
    if db_type == 'oracle':
        import oracledb
        kind = opts.get('opt_conn_type') or 'basic'
        extra = {}
        if kind == 'tns':
            if not opts.get('opt_tns_alias'):
                raise ValueError('Enter the TNS alias.')
            dsn = opts['opt_tns_alias']
            if opts.get('opt_tns_dir'):
                extra['config_dir'] = opts['opt_tns_dir']
        elif kind == 'custom':
            if not opts.get('opt_dsn'):
                raise ValueError('Enter the connect string.')
            dsn = opts['opt_dsn']
        else:
            if not database:
                raise ValueError('Enter the Service Name or SID.')
            dsn = (oracledb.makedsn(host, port, sid=database) if opts.get('opt_mode') == 'sid'
                   else f'{host}:{port}/{database}')
        role = {'sysdba': oracledb.AUTH_MODE_SYSDBA, 'sysoper': oracledb.AUTH_MODE_SYSOPER}.get(opts.get('opt_role'))
        if role:
            extra['mode'] = role
        return oracledb.connect(user=username, password=password, tcp_connect_timeout=TIMEOUT, dsn=dsn, **extra)
    if db_type == 'sqlserver':
        import pymssql
        instance = (opts.get('opt_instance') or '').strip()
        server = host + chr(92) + instance if instance else host
        return pymssql.connect(server=server, port=str(port), user=username, password=password,
                               database=database or '', login_timeout=TIMEOUT, timeout=TIMEOUT)
    raise ValueError('Unsupported database type')


def _version(db_type, cur):
    sql = {'postgresql': 'SELECT version()', 'mysql': 'SELECT VERSION()', 'mariadb': 'SELECT VERSION()',
           'sqlserver': 'SELECT @@VERSION'}.get(db_type)
    if not sql:
        return ''
    try:
        cur.execute(sql)
        return str(cur.fetchone()[0]).splitlines()[0][:80]
    except Exception:
        return ''
