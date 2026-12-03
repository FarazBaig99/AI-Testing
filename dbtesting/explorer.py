"""Database Explorer: lists the objects of a database by category and fetches an object's definition.
Every list returns [{schema, name, detail}]; categories a database does not have return None (shown as 'not available')."""
import re

from .executor import QueryError, open_readonly

CATEGORIES = [
    ('tables', 'Tables', 'table'), ('views', 'Views', 'eye'), ('procedures', 'Stored Procedures', 'gear'),
    ('functions', 'Functions', 'braces'), ('triggers', 'Triggers', 'lightning'), ('indexes', 'Indexes', 'list-ol'),
    ('constraints', 'Constraints', 'link-45deg'), ('sequences', 'Sequences', '123'), ('packages', 'Packages', 'box'),
    ('synonyms', 'Synonyms', 'signpost-split'), ('mviews', 'Materialized Views', 'layers'),
    ('dblinks', 'Database Links', 'diagram-2'),
]
KEYS = [k for k, _, _ in CATEGORIES]
LIMIT = 2000

ORA_SKIP = ("'SYS','SYSTEM','XDB','MDSYS','CTXSYS','ORDSYS','OUTLN','DBSNMP','APPQOSSYS','WMSYS','LBACSYS',"
            "'GSMADMIN_INTERNAL','AUDSYS','OJVMSYS','DVSYS','ORDDATA','ORDPLUGINS','SI_INFORMTN_SCHEMA','OLAPSYS','ANONYMOUS'")
PG_SKIP = "('pg_catalog', 'information_schema')"
MY_SKIP = "('mysql', 'sys', 'performance_schema', 'information_schema')"

ORACLE = {
    'tables': f"SELECT owner, table_name, '' FROM all_tables WHERE owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'views': f"SELECT owner, view_name, '' FROM all_views WHERE owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'procedures': f"SELECT owner, object_name, '' FROM all_objects WHERE object_type = 'PROCEDURE' AND owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'functions': f"SELECT owner, object_name, '' FROM all_objects WHERE object_type = 'FUNCTION' AND owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'triggers': f"SELECT owner, trigger_name, table_name FROM all_triggers WHERE owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'indexes': f"SELECT owner, index_name, table_name FROM all_indexes WHERE owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'constraints': f"SELECT owner, constraint_name, table_name || ' (' || constraint_type || ')' FROM all_constraints WHERE owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'sequences': f"SELECT sequence_owner, sequence_name, '' FROM all_sequences WHERE sequence_owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'packages': f"SELECT owner, object_name, '' FROM all_objects WHERE object_type = 'PACKAGE' AND owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'synonyms': f"SELECT owner, synonym_name, table_owner || '.' || table_name FROM all_synonyms WHERE owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'mviews': f"SELECT owner, mview_name, '' FROM all_mviews WHERE owner NOT IN ({ORA_SKIP}) ORDER BY 1, 2",
    'dblinks': "SELECT owner, db_link, host FROM all_db_links ORDER BY 1, 2",
}
POSTGRES = {
    'tables': f"SELECT table_schema, table_name, '' FROM information_schema.tables WHERE table_type = 'BASE TABLE' AND table_schema NOT IN {PG_SKIP} ORDER BY 1, 2",
    'views': f"SELECT table_schema, table_name, '' FROM information_schema.views WHERE table_schema NOT IN {PG_SKIP} ORDER BY 1, 2",
    'procedures': f"SELECT n.nspname, p.proname, '' FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE p.prokind = 'p' AND n.nspname NOT IN {PG_SKIP} ORDER BY 1, 2",
    'functions': f"SELECT n.nspname, p.proname, '' FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE p.prokind = 'f' AND n.nspname NOT IN {PG_SKIP} ORDER BY 1, 2",
    'triggers': f"SELECT DISTINCT trigger_schema, trigger_name, event_object_table FROM information_schema.triggers WHERE trigger_schema NOT IN {PG_SKIP} ORDER BY 1, 2",
    'indexes': f"SELECT schemaname, indexname, tablename FROM pg_indexes WHERE schemaname NOT IN {PG_SKIP} ORDER BY 1, 2",
    'constraints': f"SELECT constraint_schema, constraint_name, table_name || ' (' || constraint_type || ')' FROM information_schema.table_constraints WHERE constraint_schema NOT IN {PG_SKIP} ORDER BY 1, 2",
    'sequences': f"SELECT sequence_schema, sequence_name, '' FROM information_schema.sequences WHERE sequence_schema NOT IN {PG_SKIP} ORDER BY 1, 2",
    'packages': None, 'synonyms': None,
    'mviews': f"SELECT schemaname, matviewname, '' FROM pg_matviews WHERE schemaname NOT IN {PG_SKIP} ORDER BY 1, 2",
    'dblinks': "SELECT '', srvname, '' FROM pg_foreign_server ORDER BY 2",
}
MYSQL = {
    'tables': f"SELECT table_schema, table_name, '' FROM information_schema.tables WHERE table_type = 'BASE TABLE' AND table_schema NOT IN {MY_SKIP} ORDER BY 1, 2",
    'views': f"SELECT table_schema, table_name, '' FROM information_schema.views WHERE table_schema NOT IN {MY_SKIP} ORDER BY 1, 2",
    'procedures': f"SELECT routine_schema, routine_name, '' FROM information_schema.routines WHERE routine_type = 'PROCEDURE' AND routine_schema NOT IN {MY_SKIP} ORDER BY 1, 2",
    'functions': f"SELECT routine_schema, routine_name, '' FROM information_schema.routines WHERE routine_type = 'FUNCTION' AND routine_schema NOT IN {MY_SKIP} ORDER BY 1, 2",
    'triggers': f"SELECT trigger_schema, trigger_name, event_object_table FROM information_schema.triggers WHERE trigger_schema NOT IN {MY_SKIP} ORDER BY 1, 2",
    'indexes': f"SELECT DISTINCT table_schema, index_name, table_name FROM information_schema.statistics WHERE table_schema NOT IN {MY_SKIP} ORDER BY 1, 2",
    'constraints': f"SELECT constraint_schema, constraint_name, CONCAT(table_name, ' (', constraint_type, ')') FROM information_schema.table_constraints WHERE constraint_schema NOT IN {MY_SKIP} ORDER BY 1, 2",
    'sequences': None, 'packages': None, 'synonyms': None, 'mviews': None, 'dblinks': None,
}
MARIADB = dict(MYSQL, sequences=f"SELECT table_schema, table_name, '' FROM information_schema.tables WHERE table_type = 'SEQUENCE' AND table_schema NOT IN {MY_SKIP} ORDER BY 1, 2")
MSSQL = {
    'tables': "SELECT table_schema, table_name, '' FROM INFORMATION_SCHEMA.TABLES WHERE table_type = 'BASE TABLE' ORDER BY 1, 2",
    'views': "SELECT table_schema, table_name, '' FROM INFORMATION_SCHEMA.VIEWS ORDER BY 1, 2",
    'procedures': "SELECT routine_schema, routine_name, '' FROM INFORMATION_SCHEMA.ROUTINES WHERE routine_type = 'PROCEDURE' ORDER BY 1, 2",
    'functions': "SELECT routine_schema, routine_name, '' FROM INFORMATION_SCHEMA.ROUTINES WHERE routine_type = 'FUNCTION' ORDER BY 1, 2",
    'triggers': "SELECT s.name, t.name, o.name FROM sys.triggers t JOIN sys.objects o ON t.parent_id = o.object_id JOIN sys.schemas s ON o.schema_id = s.schema_id ORDER BY 1, 2",
    'indexes': "SELECT s.name, i.name, o.name FROM sys.indexes i JOIN sys.objects o ON i.object_id = o.object_id JOIN sys.schemas s ON o.schema_id = s.schema_id WHERE i.name IS NOT NULL AND o.is_ms_shipped = 0 ORDER BY 1, 2",
    'constraints': "SELECT constraint_schema, constraint_name, table_name + ' (' + constraint_type + ')' FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS ORDER BY 1, 2",
    'sequences': "SELECT s.name, q.name, '' FROM sys.sequences q JOIN sys.schemas s ON q.schema_id = s.schema_id ORDER BY 1, 2",
    'packages': None,
    'synonyms': "SELECT s.name, y.name, y.base_object_name FROM sys.synonyms y JOIN sys.schemas s ON y.schema_id = s.schema_id ORDER BY 1, 2",
    'mviews': None,
    'dblinks': "SELECT '', name, data_source FROM sys.servers WHERE is_linked = 1 ORDER BY 2",
}
SQLITE = {
    'tables': "SELECT 'main', name, '' FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY 2",
    'views': "SELECT 'main', name, '' FROM sqlite_master WHERE type = 'view' ORDER BY 2",
    'triggers': "SELECT 'main', name, tbl_name FROM sqlite_master WHERE type = 'trigger' ORDER BY 2",
    'indexes': "SELECT 'main', name, tbl_name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%' ORDER BY 2",
}
CATALOG = {'oracle': ORACLE, 'postgresql': POSTGRES, 'mysql': MYSQL, 'mariadb': MARIADB, 'sqlserver': MSSQL,
           'sqlite': SQLITE}


def supported(db_type):
    return {k: bool(CATALOG.get(db_type, {}).get(k)) for k in KEYS}


def list_objects(c, category):
    """[{schema, name, detail}] of one category, or None when this database has no such object type."""
    sql = CATALOG.get(c.db_type, {}).get(category)
    if category not in KEYS:
        raise QueryError('Unknown object type.')
    if not sql:
        return None
    conn = _connect(c)
    try:
        cur = conn.cursor()
        cur.execute(sql)
        return [{'schema': str(r[0] or ''), 'name': str(r[1]), 'detail': str(r[2] or '')} for r in cur.fetchmany(LIMIT)]
    except Exception as exc:
        raise QueryError(f'{type(exc).__name__}: {str(exc)[:300]}')
    finally:
        _close(conn)


IDENT = re.compile(r'^[\w$#. -]{1,200}$')
ORACLE_TYPES = {'tables': 'TABLE', 'views': 'VIEW', 'procedures': 'PROCEDURE', 'functions': 'FUNCTION',
                'triggers': 'TRIGGER', 'indexes': 'INDEX', 'sequences': 'SEQUENCE', 'packages': 'PACKAGE',
                'synonyms': 'SYNONYM', 'mviews': 'MATERIALIZED_VIEW'}


def definition(c, category, schema, name):
    """The source/DDL text of one object, or raises QueryError when this kind has no definition here."""
    if not IDENT.match(name or '') or not IDENT.match(schema or 'x'):
        raise QueryError('Bad object name.')
    conn = _connect(c)
    try:
        cur = conn.cursor()
        t = c.db_type
        if t == 'oracle':
            kind = ORACLE_TYPES.get(category)
            if not kind:
                raise QueryError('No definition is available for this object type.')
            cur.execute('SELECT DBMS_METADATA.GET_DDL(:1, :2, :3) FROM dual', [kind, name, schema])
            row = cur.fetchone()
            return _text(row[0]) if row else ''
        if t == 'postgresql':
            return _pg_definition(cur, category, schema, name)
        if t in ('mysql', 'mariadb'):
            kind = {'tables': 'TABLE', 'views': 'VIEW', 'procedures': 'PROCEDURE', 'functions': 'FUNCTION',
                    'triggers': 'TRIGGER'}.get(category)
            if not kind:
                raise QueryError('No definition is available for this object type.')
            cur.execute(f'SHOW CREATE {kind} `{schema.replace("`", "")}`.`{name.replace("`", "")}`')
            row = cur.fetchone()
            return next((str(v) for v in row[2:] if v and 'create' in str(v).lower()[:20]), str(row[1])) if row else ''
        if t == 'sqlserver':
            cur.execute('SELECT OBJECT_DEFINITION(OBJECT_ID(%s))', (f'{schema}.{name}' if schema else name,))
            row = cur.fetchone()
            if not row or not row[0]:
                raise QueryError('This object has no stored definition.')
            return str(row[0])
        if t == 'sqlite':
            cur.execute('SELECT sql FROM sqlite_master WHERE name = ?', (name,))
            row = cur.fetchone()
            return str(row[0]) if row and row[0] else ''
        raise QueryError('Definitions are not available for this database yet.')
    except QueryError:
        raise
    except Exception as exc:
        raise QueryError(f'{type(exc).__name__}: {str(exc)[:300]}')
    finally:
        _close(conn)


def _pg_definition(cur, category, schema, name):
    q = {
        'views': ("SELECT pg_get_viewdef(c.oid, true) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                  "WHERE n.nspname = %s AND c.relname = %s", 'CREATE OR REPLACE VIEW {s}.{n} AS\n'),
        'mviews': ("SELECT definition FROM pg_matviews WHERE schemaname = %s AND matviewname = %s",
                   'CREATE MATERIALIZED VIEW {s}.{n} AS\n'),
        'procedures': ("SELECT pg_get_functiondef(p.oid) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                       "WHERE n.nspname = %s AND p.proname = %s LIMIT 1", ''),
        'functions': ("SELECT pg_get_functiondef(p.oid) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                      "WHERE n.nspname = %s AND p.proname = %s LIMIT 1", ''),
        'triggers': ("SELECT pg_get_triggerdef(t.oid) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                     "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND t.tgname = %s LIMIT 1", ''),
        'indexes': ("SELECT indexdef FROM pg_indexes WHERE schemaname = %s AND indexname = %s", ''),
    }.get(category)
    if not q:
        raise QueryError('No definition is available for this object type.')
    cur.execute(q[0], (schema, name))
    row = cur.fetchone()
    return (q[1].format(s=schema, n=name) + str(row[0])) if row and row[0] else ''


def _text(v):
    if hasattr(v, 'read'):
        v = v.read()
    return str(v or '').strip()


def _connect(c):
    try:
        return open_readonly(c)
    except QueryError:
        raise
    except ImportError:
        raise QueryError(f'The Python driver for {c.type_label} is not installed on the server.')
    except Exception as exc:
        raise QueryError(f'Could not connect to "{c.name}": {type(exc).__name__}: {str(exc)[:200]}')


def _close(conn):
    try:
        conn.rollback()
    except Exception:
        pass
    try:
        conn.close()
    except Exception:
        pass
