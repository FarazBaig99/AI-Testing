"""Only read-only SELECT statements may run from the Studio. The check works on the final SQL (after {{variables}}
are filled in). It is a safety net on top of read-only database sessions and read-only database users, never the
only protection."""
import re

import sqlparse

FORBIDDEN = {
    'INSERT', 'UPDATE', 'DELETE', 'MERGE', 'DROP', 'ALTER', 'CREATE', 'TRUNCATE', 'GRANT', 'REVOKE', 'EXEC',
    'EXECUTE', 'CALL', 'INTO', 'COPY', 'LOCK', 'SET', 'VACUUM', 'ATTACH', 'DETACH', 'PRAGMA', 'RENAME', 'COMMENT',
    'BEGIN', 'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'DECLARE', 'ANALYZE', 'REINDEX', 'OPTIMIZE', 'LOAD', 'HANDLER',
    'DO', 'PREPARE', 'DEALLOCATE', 'USE', 'SHUTDOWN', 'KILL',
}
DANGEROUS_FUNCTIONS = re.compile(
    r'\b(dbms_\w+|utl_\w+|xp_\w+|sp_\w+|pg_read_\w+|pg_ls_\w+|pg_sleep|lo_\w+|dblink\w*|load_file|sleep|benchmark'
    r'|openrowset|opendatasource|sys_exec|sys_eval)\b', re.I)
FOR_UPDATE = re.compile(r'\bfor\s+(update|share|no\s+key\s+update)\b', re.I)
STRING_OR_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|\[[^\]]*\]")


class NotReadOnly(ValueError):
    pass


def strip_literals(sql):
    """The SQL without comments, string literals and quoted identifiers (what is left is keywords and names)."""
    cleaned = sqlparse.format(sql, strip_comments=True)
    return STRING_OR_QUOTED.sub(' ', cleaned)


def check_readonly(sql):
    """Returns the cleaned single statement, or raises NotReadOnly with a reason a tester can understand."""
    if not sql or not sql.strip():
        raise NotReadOnly('Write a SELECT query first.')
    statements = [s for s in sqlparse.parse(sql) if str(s).strip().strip(';').strip()]
    if len(statements) != 1:
        raise NotReadOnly('Run one SELECT at a time.')
    statement = str(statements[0]).strip().rstrip(';').strip()
    bare = strip_literals(statement)
    if ';' in bare:
        raise NotReadOnly('Run one SELECT at a time.')
    first = bare.lstrip('( \n\t').split(None, 1)[0].upper() if bare.strip() else ''
    if first not in ('SELECT', 'WITH'):
        raise NotReadOnly('Only SELECT queries are allowed (read-only).')
    for word in re.findall(r'[A-Za-z_]+', bare):
        if word.upper() in FORBIDDEN:
            raise NotReadOnly(f'"{word.upper()}" is not allowed: only read-only SELECT queries can run.')
    if FOR_UPDATE.search(bare):
        raise NotReadOnly('SELECT ... FOR UPDATE locks rows, so it is not allowed.')
    found = DANGEROUS_FUNCTIONS.search(bare)
    if found:
        raise NotReadOnly(f'The function "{found.group(0)}" is not allowed in a read-only query.')
    return statement
