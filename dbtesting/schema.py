"""Table and column discovery for IntelliSense and for finding which database a table lives in."""
import re

from django.utils import timezone

from .executor import QueryError, open_readonly

MAX_TABLES = 5000

QUERIES = {
    'postgresql': ("SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
                   "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
                   "ORDER BY table_schema, table_name, ordinal_position"),
    'mysql': ("SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
              "WHERE table_schema NOT IN ('mysql', 'sys', 'performance_schema', 'information_schema') "
              "ORDER BY table_schema, table_name, ordinal_position"),
    'oracle': ("SELECT owner, table_name, column_name, data_type FROM all_tab_columns WHERE owner NOT IN "
               "('SYS', 'SYSTEM', 'XDB', 'MDSYS', 'CTXSYS', 'ORDSYS', 'OUTLN', 'DBSNMP', 'APPQOSSYS', 'WMSYS', "
               "'LBACSYS', 'GSMADMIN_INTERNAL', 'AUDSYS', 'OJVMSYS', 'DVSYS') ORDER BY owner, table_name, column_id"),
    'sqlserver': ("SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
                  "WHERE table_schema NOT IN ('sys', 'INFORMATION_SCHEMA') "
                  "ORDER BY table_schema, table_name, ordinal_position"),
}
QUERIES['mariadb'] = QUERIES['mysql']


def discover(c):
    """[{schema, name, columns: [[name, type]]}] read from the database's catalog."""
    if c.db_type == 'sqlite':
        return _sqlite_tables(c)
    sql = QUERIES.get(c.db_type)
    if not sql:
        raise QueryError(f'Table discovery is not available for {c.type_label} yet.')
    try:
        conn = open_readonly(c)
    except QueryError:
        raise
    except Exception as exc:
        raise QueryError(f'Could not connect to "{c.name}": {type(exc).__name__}: {str(exc)[:200]}')
    tables, index = [], {}
    try:
        cur = conn.cursor()
        cur.execute(sql)
        for schema, table, column, dtype in cur.fetchall():
            key = (schema, table)
            if key not in index:
                if len(tables) >= MAX_TABLES:
                    continue
                index[key] = {'schema': str(schema), 'name': str(table), 'columns': []}
                tables.append(index[key])
            index[key]['columns'].append([str(column), str(dtype or '')])
    except Exception as exc:
        raise QueryError(f'{type(exc).__name__}: {str(exc)[:300]}')
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
    return tables


def _sqlite_tables(c):
    conn = open_readonly(c)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                                            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return [{'schema': 'main', 'name': n,
                 'columns': [[col[1], col[2] or ''] for col in conn.execute(f'PRAGMA table_info("{n}")')]}
                for n in names[:MAX_TABLES]]
    finally:
        conn.close()


def refresh(c):
    tables = discover(c)
    c.schema_cache = {'tables': tables}
    c.schema_loaded_at = timezone.now()
    c.save(update_fields=['schema_cache', 'schema_loaded_at'])
    return tables


def tables_of(c):
    return (c.schema_cache or {}).get('tables', [])


REF_RE = re.compile(r'\b(?:from|join)\s+([A-Za-z_][\w$]*)\s*\.\s*([A-Za-z_][\w$#]*)', re.I)
BARE_RE = re.compile(r'\b(?:from|join)\s+([A-Za-z_][\w$#]*)(?![\w$#]|\s*\.)', re.I)
CTE_RE = re.compile(r'\b([A-Za-z_]\w*)\s+as\s*\(', re.I)


def referenced_tables(sql):
    """[(schema, table)] written as SCHEMA.TABLE after FROM/JOIN, plus bare table names as (None, table)."""
    out = [(a, b) for a, b in REF_RE.findall(sql)]
    ctes = {n.lower() for n in CTE_RE.findall(sql)}
    out += [(None, t) for t in BARE_RE.findall(sql) if t.lower() not in ctes | {'select', 'lateral', 'unnest'}]
    return out


def find_connections(sql, connections):
    """Which of `connections` hold every table the SQL names? Returns (matching, unknown_tables).
    A table is unknown when no connection with a loaded schema has it."""
    refs = referenced_tables(sql)
    holders, unknown = [], []
    for schema, table in refs:
        found = [c for c in connections if any(
            t['name'].lower() == table.lower() and (schema is None or t['schema'].lower() == schema.lower())
            for t in tables_of(c))]
        if not found:
            unknown.append(f'{schema}.{table}' if schema else table)
        holders.append(found)
    common = None
    for found in holders:
        ids = {c.pk for c in found}
        common = ids if common is None else common & ids
    return [c for c in connections if common and c.pk in common], unknown, holders
