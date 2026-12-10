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

# declared foreign keys: (schema, table, column, ref_schema, ref_table, ref_column)
FK_QUERIES = {
    'postgresql': ("SELECT tc.table_schema, tc.table_name, kcu.column_name, "
                   "ccu.table_schema, ccu.table_name, ccu.column_name "
                   "FROM information_schema.table_constraints tc "
                   "JOIN information_schema.key_column_usage kcu "
                   "  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
                   "JOIN information_schema.constraint_column_usage ccu "
                   "  ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema "
                   "WHERE tc.constraint_type = 'FOREIGN KEY' "
                   "AND tc.table_schema NOT IN ('pg_catalog', 'information_schema')"),
    'mysql': ("SELECT table_schema, table_name, column_name, "
              "referenced_table_schema, referenced_table_name, referenced_column_name "
              "FROM information_schema.key_column_usage "
              "WHERE referenced_table_name IS NOT NULL "
              "AND table_schema NOT IN ('mysql', 'sys', 'performance_schema', 'information_schema')"),
    'oracle': ("SELECT a.owner, a.table_name, a.column_name, c_pk.owner, c_pk.table_name, b.column_name "
               "FROM all_cons_columns a "
               "JOIN all_constraints c ON a.owner = c.owner AND a.constraint_name = c.constraint_name "
               "JOIN all_constraints c_pk ON c.r_owner = c_pk.owner AND c.r_constraint_name = c_pk.constraint_name "
               "JOIN all_cons_columns b ON c_pk.owner = b.owner AND c_pk.constraint_name = b.constraint_name "
               "  AND a.position = b.position "
               "WHERE c.constraint_type = 'R' AND a.owner NOT IN "
               "('SYS', 'SYSTEM', 'XDB', 'MDSYS', 'CTXSYS', 'ORDSYS', 'OUTLN', 'DBSNMP', 'APPQOSSYS', 'WMSYS', "
               "'LBACSYS', 'GSMADMIN_INTERNAL', 'AUDSYS', 'OJVMSYS', 'DVSYS')"),
    'sqlserver': ("SELECT fk_sch.name, fk_tab.name, fk_col.name, pk_sch.name, pk_tab.name, pk_col.name "
                  "FROM sys.foreign_key_columns fkc "
                  "JOIN sys.tables fk_tab ON fkc.parent_object_id = fk_tab.object_id "
                  "JOIN sys.schemas fk_sch ON fk_tab.schema_id = fk_sch.schema_id "
                  "JOIN sys.columns fk_col ON fkc.parent_object_id = fk_col.object_id AND fkc.parent_column_id = fk_col.column_id "
                  "JOIN sys.tables pk_tab ON fkc.referenced_object_id = pk_tab.object_id "
                  "JOIN sys.schemas pk_sch ON pk_tab.schema_id = pk_sch.schema_id "
                  "JOIN sys.columns pk_col ON fkc.referenced_object_id = pk_col.object_id AND fkc.referenced_column_id = pk_col.column_id"),
}
FK_QUERIES['mariadb'] = FK_QUERIES['mysql']


def _fk_dict(schema_, table, column, ref_schema, ref_table, ref_column):
    return {'schema': str(schema_), 'table': str(table), 'column': str(column),
            'ref_schema': str(ref_schema), 'ref_table': str(ref_table), 'ref_column': str(ref_column)}


def discover(c):
    """(tables, foreign_keys): tables as [{schema, name, columns: [[name, type]]}], foreign_keys as declared by
    the database's own catalog (see _fk_dict); an empty list where the catalog has none, or discovery for that
    kind of key is not implemented."""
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
        foreign_keys = []
        fk_sql = FK_QUERIES.get(c.db_type)
        if fk_sql:
            try:
                cur.execute(fk_sql)
                foreign_keys = [_fk_dict(*row) for row in cur.fetchall()]
            except Exception:
                pass          # declared FKs are a bonus; missing catalog privileges must not break discovery
    except Exception as exc:
        raise QueryError(f'{type(exc).__name__}: {str(exc)[:300]}')
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
    return tables, foreign_keys


def _sqlite_tables(c):
    conn = open_readonly(c)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                                            "AND name NOT LIKE 'sqlite_%' ORDER BY name")][:MAX_TABLES]
        tables, foreign_keys = [], []
        for n in names:
            tables.append({'schema': 'main', 'name': n,
                           'columns': [[col[1], col[2] or ''] for col in conn.execute(f'PRAGMA table_info("{n}")')]})
            for row in conn.execute(f'PRAGMA foreign_key_list("{n}")'):
                # (id, seq, table, from, to, on_update, on_delete, match); to is '' when it means the ref's own PK
                ref_table, from_col, to_col = row[2], row[3], row[4]
                foreign_keys.append(_fk_dict('main', n, from_col, 'main', ref_table, to_col or 'id'))
        return tables, foreign_keys
    finally:
        conn.close()


def refresh(c):
    tables, foreign_keys = discover(c)
    c.schema_cache = {'tables': tables, 'foreign_keys': foreign_keys}
    c.schema_loaded_at = timezone.now()
    c.save(update_fields=['schema_cache', 'schema_loaded_at'])
    return tables


def tables_of(c):
    return (c.schema_cache or {}).get('tables', [])


def foreign_keys_of(c):
    return (c.schema_cache or {}).get('foreign_keys', [])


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
