"""Join suggestions for the Studio editor: which tables a query could join, and on what columns, based on the
database's own declared foreign keys plus a naming-convention guess for everything the catalog does not declare
(common on legacy / ad-hoc schemas: an `orders.customer_id` with no formal FK still means "customers.id").
"""
import re

from . import schema

PK_NAMES = {'id', 'pk', 'uuid', 'guid', 'rowid'}
# a trailing _id / Id / _code / Code / _no / No / _key / Key names the table it probably points at
ID_SUFFIX = re.compile(r'^(.+?)(?:_id|Id|ID|_code|Code|_no|No|_key|Key)$')


def _singular(word):
    w = word.lower()
    if w.endswith('ies') and len(w) > 3:
        return w[:-3] + 'y'
    if w.endswith('ses'):
        return w[:-2]
    if w.endswith('s') and not w.endswith('ss'):
        return w[:-1]
    return w


def _table_match(stem, tables, skip):
    """The table (from `tables`, excluding `skip`) whose name best matches the bare word `stem`
    (e.g. "customer" -> table "customers"), singular/plural and case differences ignored."""
    want = _singular(stem)
    for t in tables:
        if t is skip:
            continue
        if _singular(t['name']) == want or t['name'].lower() == stem.lower():
            return t
    return None


def _pk_column(table):
    cols = [c for c, _ in table['columns']]
    lower = {c.lower(): c for c in cols}
    for candidate in (f"{table['name'].lower()}id", f"{table['name'].lower()}_id", 'id', 'pk'):
        if candidate in lower:
            return lower[candidate]
    return None


def inferred(tables):
    """Naming-based guesses: [{schema, table, column, ref_schema, ref_table, ref_column, kind: 'inferred'}]."""
    out = []
    for t in tables:
        for col, _dtype in t['columns']:
            if col.lower() == 'id':
                continue
            m = ID_SUFFIX.match(col)
            if not m:
                continue
            target = _table_match(m.group(1), tables, skip=t)
            if target is None:
                continue
            ref_col = _pk_column(target)
            if not ref_col:
                continue
            out.append({'schema': t['schema'], 'table': t['name'], 'column': col, 'ref_schema': target['schema'],
                       'ref_table': target['name'], 'ref_column': ref_col, 'kind': 'inferred'})
    return out


def relationships(connection):
    """Every relationship known for this connection's loaded tables: declared foreign keys first (as read from
    the database's own catalog by schema.refresh), then a naming guess for anything not already declared."""
    tables = schema.tables_of(connection)
    declared = [dict(fk, kind='declared') for fk in schema.foreign_keys_of(connection)]
    have = {(d['schema'].lower(), d['table'].lower(), d['column'].lower()) for d in declared}
    guessed = [g for g in inferred(tables) if (g['schema'].lower(), g['table'].lower(), g['column'].lower()) not in have]
    return declared + guessed


def _qualify(schema_name, table, db_type):
    return table if db_type == 'sqlite' or not schema_name else f'{schema_name}.{table}'


def suggest(connection, referenced_tables):
    """Which other tables could be joined to the ones already in the query (`referenced_tables`, as
    schema.referenced_tables returns them), and on what columns. One entry per candidate table, best match
    first; a table already in the query is left out."""
    rels = relationships(connection)
    in_query = {(s or '', t.lower()) for s, t in referenced_tables}
    by_table = {}
    for r in rels:
        left_in = (r['schema'] or '', r['table'].lower()) in in_query
        right_in = (r['ref_schema'] or '', r['ref_table'].lower()) in in_query
        if left_in == right_in:          # both or neither side already in the query: nothing new to suggest
            continue
        other_schema, other_table = (r['ref_schema'], r['ref_table']) if left_in else (r['schema'], r['table'])
        anchor_schema, anchor_table = (r['schema'], r['table']) if left_in else (r['ref_schema'], r['ref_table'])
        anchor_col, other_col = (r['column'], r['ref_column']) if left_in else (r['ref_column'], r['column'])
        key = (other_schema.lower(), other_table.lower())
        entry = by_table.setdefault(key, {'schema': other_schema, 'table': other_table, 'kind': r['kind'],
                                          'via': []})
        if r['kind'] == 'declared':
            entry['kind'] = 'declared'
        entry['via'].append({'anchor_schema': anchor_schema, 'anchor_table': anchor_table, 'anchor_column': anchor_col,
                             'other_column': other_col})
    out = list(by_table.values())
    out.sort(key=lambda e: (e['kind'] != 'declared', e['table'].lower()))
    for e in out:
        a = e['via'][0]
        e['sql'] = (f"JOIN {_qualify(e['schema'], e['table'], connection.db_type)} "
                    f"ON {_qualify(a['anchor_schema'], a['anchor_table'], connection.db_type)}.{a['anchor_column']} "
                    f"= {_qualify(e['schema'], e['table'], connection.db_type)}.{a['other_column']}")
    return out
