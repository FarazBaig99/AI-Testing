import json
import os
import sqlite3
import tempfile
import uuid

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from apitesting.models import ProjectVariables
from projects.models import Project

from . import explorer, finder, schema, studio
from .executor import QueryError, jsonable, looks_like_several_statements, run_select, split_statements
from .guard import NotReadOnly, check_readonly
from .models import DbConnection, DbStep


class GuardTests(TestCase):
    def test_select_and_with_are_allowed(self):
        self.assertEqual(check_readonly('SELECT 1;'), 'SELECT 1')
        check_readonly('with a as (select 1 x) select x from a')
        check_readonly("select 'drop table x' as t from dual")           # keyword inside a string is fine
        check_readonly('select id from t -- delete everything')           # keyword inside a comment is fine
        check_readonly('select REPLACE(name, \'a\', \'b\') from t')

    def test_writes_and_ddl_are_blocked(self):
        for sql in ['delete from t', 'update t set a=1', 'insert into t values (1)', 'drop table t', 'truncate t',
                    'select * into backup from t', 'select 1; drop table t', 'select * from t for update',
                    'with x as (select 1) delete from t', 'exec sp_who', 'select pg_sleep(5)',
                    'select dbms_lock.sleep(5) from dual', 'merge into t using s on (1=1)', 'call p()', '']:
            with self.assertRaises(NotReadOnly, msg=sql):
                check_readonly(sql)


class FillTests(TestCase):
    def test_fill_escapes_quotes_and_reports_missing(self):
        text, missing = studio.fill("select * from t where n = '{{name}}' and x = {{other}}", {'name': "O'Neil"})
        self.assertEqual(missing, ['other'])
        self.assertIn("'O''Neil'", text)

    def test_variable_names(self):
        self.assertEqual(studio.variable_names('{{a}} {{ b }} {{a}}'), ['a', 'b'])


def make_result(columns, rows):
    return {'columns': columns, 'rows': rows}


class CheckTests(TestCase):
    result = make_result(['ID', 'STATUS', 'AMOUNT', 'NOTE'], [['1', 'ACTIVE', 10.5, None], ['2', 'CLOSED', 3, 'x']])

    def ev(self, **check):
        return studio.evaluate_check(self.result, check, {'who': 'ACTIVE'})

    def test_operators(self):
        self.assertTrue(self.ev(column='status', op='eq', expected='ACTIVE')['ok'])
        self.assertTrue(self.ev(column='STATUS', op='eq', expected='{{who}}')['ok'])
        self.assertTrue(self.ev(column='status', row=2, op='ne', expected='ACTIVE')['ok'])
        self.assertTrue(self.ev(column='amount', op='gt', expected='10')['ok'])
        self.assertTrue(self.ev(column='amount', row=2, op='lte', expected='3')['ok'])
        self.assertTrue(self.ev(column='note', op='is_null')['ok'])
        self.assertTrue(self.ev(column='note', row=2, op='not_null')['ok'])
        self.assertTrue(self.ev(column='status', op='contains', expected='act')['ok'])
        self.assertTrue(self.ev(column='id', op='regex', expected=r'^\d+$')['ok'])
        self.assertTrue(self.ev(op='rows_eq', expected='2')['ok'])
        self.assertTrue(self.ev(op='rows_gt', expected='1')['ok'])

    def test_failures_and_missing_cells(self):
        self.assertFalse(self.ev(column='status', op='eq', expected='CLOSED')['ok'])
        bad = self.ev(column='nope', op='eq', expected='1')
        self.assertFalse(bad['ok'])
        self.assertIn('not in the answer', bad['error'])
        self.assertFalse(self.ev(column='status', row=9, op='eq', expected='x')['ok'])

    def test_row_defaults_to_one(self):
        self.assertEqual(studio.cell(self.result, 'id', None), (True, '1'))
        self.assertEqual(studio.cell(self.result, '2', 2), (True, 'CLOSED'))


class JsonableTests(TestCase):
    def test_sixteen_bytes_become_uuid(self):
        u = uuid.uuid4()
        self.assertEqual(jsonable(u.bytes), str(u))
        self.assertEqual(jsonable(u), str(u))
        self.assertEqual(jsonable(b'\x01\x02'), '0x0102')


class StudioFlowTests(TestCase):
    """Runs real queries against a temporary SQLite file."""

    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        db = sqlite3.connect(self.path)
        db.executescript("CREATE TABLE orders (id TEXT, status TEXT, total REAL);"
                         "INSERT INTO orders VALUES ('a1', 'NEW', 10), ('a2', 'DONE', 20);")
        db.commit()
        db.close()
        self.conn = DbConnection.objects.create(project=self.project, name='local', db_type='sqlite', database=self.path)

    def tearDown(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def count_orders(self):
        db = sqlite3.connect(self.path)
        try:
            return db.execute('select count(*) from orders').fetchone()[0]
        finally:
            db.close()

    def test_run_select_returns_rows(self):
        res = run_select(self.conn, 'select id, status from orders order by id')
        self.assertEqual(res['columns'], ['id', 'status'])
        self.assertEqual(res['rows'], [['a1', 'NEW'], ['a2', 'DONE']])

    def test_read_only_connection_blocks_writes(self):
        self.conn.options = {'opt_access': 'read_only'}
        self.conn.save()
        self.assertTrue(DbConnection.objects.get(pk=self.conn.pk).read_only)
        with self.assertRaises(NotReadOnly):
            run_select(self.conn, "delete from orders")
        with self.assertRaises(NotReadOnly):
            run_select(self.conn, "select 1; drop table orders")
        self.assertEqual(self.count_orders(), 2)

    def test_read_write_connection_runs_dml_and_ddl_and_commits(self):
        res = run_select(self.conn, "insert into orders values ('a3', 'NEW', 5);")
        self.assertEqual((res['columns'], res['rowcount'], res['changed']), ([], 1, True))
        self.assertEqual(self.count_orders(), 3)
        res = run_select(self.conn, "update orders set status = 'DONE' where status = 'NEW'")
        self.assertEqual(res['rowcount'], 2)
        run_select(self.conn, 'create table extra (x integer)')
        tables, _foreign_keys = schema.discover(self.conn)
        self.assertIn('extra', [t['name'] for t in tables])
        res = run_select(self.conn, "delete from orders where id = 'a3'")
        self.assertEqual(res['rowcount'], 1)
        self.assertEqual(self.count_orders(), 2)
        with self.assertRaises(QueryError):
            run_select(self.conn, 'insert into nothere values (1)')

    def test_explorer_lists_and_defines_objects(self):
        db = sqlite3.connect(self.path)
        db.executescript("CREATE VIEW open_orders AS SELECT * FROM orders WHERE status = 'NEW';"
                         "CREATE INDEX ix_status ON orders (status);")
        db.commit()
        db.close()
        names = lambda cat: [i['name'] for i in explorer.list_objects(self.conn, cat)]
        self.assertEqual(names('tables'), ['orders'])
        self.assertEqual(names('views'), ['open_orders'])
        self.assertEqual(names('indexes'), ['ix_status'])
        self.assertIsNone(explorer.list_objects(self.conn, 'packages'))          # SQLite has no packages
        self.assertEqual([k for k, ok in explorer.supported('oracle').items() if not ok], [])
        self.assertIn('CREATE VIEW open_orders', explorer.definition(self.conn, 'views', 'main', 'open_orders'))
        with self.assertRaises(QueryError):
            explorer.definition(self.conn, 'views', 'main', 'bad;name')

    def test_schema_discovery_and_connection_lookup(self):
        tables = schema.refresh(self.conn)
        self.assertEqual(tables[0]['name'], 'orders')
        self.assertEqual([c[0] for c in tables[0]['columns']], ['id', 'status', 'total'])
        other = DbConnection.objects.create(project=self.project, name='other', db_type='sqlite', database=self.path)
        matching, unknown, _ = schema.find_connections('select * from main.orders', [self.conn])
        self.assertEqual(matching, [self.conn])
        _, unknown, _ = schema.find_connections('select * from nothere', [self.conn, other])
        self.assertEqual(unknown, ['nothere'])

    def test_all_databases_finds_the_database_of_the_table(self):
        schema.refresh(self.conn)
        found = studio.pick_connection(self.project, 'all', 'select * from main.orders')
        self.assertEqual(found, self.conn)
        with self.assertRaises(QueryError):
            studio.pick_connection(self.project, 'all', 'select * from main.missing')

    def test_step_trial_does_not_write_variables_but_commit_does(self):
        ProjectVariables.for_project(self.project).variables = [{'key': 'want', 'value': 'DONE', 'enabled': True}]
        pv = ProjectVariables.for_project(self.project)
        pv.variables = [{'key': 'want', 'value': 'DONE', 'enabled': True}]
        pv.save()
        sql = "select id, status from orders where status = '{{want}}'"
        spec = [{'name': 'orderId', 'column': 'id', 'row': 1, 'keep': True}]
        checks = [{'column': 'status', 'row': 1, 'op': 'eq', 'expected': '{{want}}'}, {'op': 'rows_eq', 'expected': '1'}]
        trial = studio.run_step(self.project, self.conn.pk, sql, spec, checks, commit=False)
        self.assertTrue(trial['ok'], trial)
        self.assertEqual(trial['captured'], {'orderId': 'a2'})
        self.assertNotIn('orderId', studio.project_values(self.project))
        real = studio.run_step(self.project, self.conn.pk, sql, spec, checks, commit=True)
        self.assertTrue(real['ok'])
        self.assertEqual(real['saved'], ['orderId'])
        self.assertEqual(studio.project_values(self.project)['orderId'], 'a2')
        # a second run updates the same variable instead of adding a duplicate
        studio.run_step(self.project, self.conn.pk, "select id from orders where status = 'NEW'",
                        [{'name': 'orderId', 'column': 'id', 'keep': True}], [], commit=True)
        rows = [r for r in ProjectVariables.for_project(self.project).variables if r['key'] == 'orderId']
        self.assertEqual([r['value'] for r in rows], ['a1'])

    def test_missing_variable_and_failed_check(self):
        res = studio.run_step(self.project, self.conn.pk, "select * from orders where id = '{{nope}}'")
        self.assertFalse(res['ok'])
        self.assertEqual(res['missing'], ['nope'])
        res = studio.run_step(self.project, self.conn.pk, 'select status from orders', [],
                              [{'column': 'status', 'op': 'eq', 'expected': 'WRONG'}])
        self.assertFalse(res['ok'])
        self.assertEqual(res['passed'], 0)
        res = studio.run_step(self.project, self.conn.pk, "select * from orders where id = '{{x}}'", test_values={'x': 'a1'})
        self.assertTrue(res['ok'])
        self.assertEqual(len(res['result']['rows']), 1)

    def test_no_password_in_responses(self):
        self.conn.password = 'S3cretPw'
        self.conn.save()
        res = studio.run_step(self.project, self.conn.pk, 'select * from nothere')
        self.assertNotIn('S3cretPw', json.dumps(res))

    def test_two_statements_separated_by_semicolon_both_run_in_turn(self):
        res = studio.run_step(self.project, self.conn.pk,
                              "select id from orders where id = 'a1'; select id from orders where id = 'a2';")
        self.assertTrue(res['ok'], res)
        self.assertEqual(len(res['statements']), 2)
        self.assertEqual([s['ok'] for s in res['statements']], [True, True])
        self.assertEqual(res['statements'][0]['result']['rows'], [['a1']])
        self.assertEqual(res['statements'][1]['result']['rows'], [['a2']])
        self.assertEqual(res['result']['rows'], [['a2']])                 # the last statement is "the" result

    def test_checks_and_variables_look_at_the_last_statement_only(self):
        spec = [{'name': 'lastId', 'column': 'id', 'row': 1, 'keep': True}]
        checks = [{'column': 'id', 'row': 1, 'op': 'eq', 'expected': 'a2'}]
        res = studio.run_step(self.project, self.conn.pk,
                              "select id from orders where id = 'a1'; select id from orders where id = 'a2';",
                              spec, checks, commit=True)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['captured'], {'lastId': 'a2'})
        self.assertEqual(studio.project_values(self.project)['lastId'], 'a2')

    def test_a_failing_statement_stops_the_ones_after_it(self):
        res = studio.run_step(self.project, self.conn.pk,
                              "select id from orders where id = 'a1'; select * from nothere; select 1;")
        self.assertFalse(res['ok'])
        self.assertEqual(len(res['statements']), 2)                       # the third one never ran
        self.assertTrue(res['statements'][0]['ok'])
        self.assertFalse(res['statements'][1]['ok'])
        self.assertIn('Statement 2 of 3', res['error'])

    def test_two_statements_with_no_semicolon_gives_a_helpful_hint(self):
        res = studio.run_step(self.project, self.conn.pk,
                              "select id from orders\nselect status from orders")
        self.assertFalse(res['ok'])
        self.assertNotIn('statements', res)                                # split_statements saw only one chunk
        self.assertIn('more than one query', res['error'])
        self.assertIn(';', res['error'])

    def test_multi_statement_write_then_read_commits_each_in_turn(self):
        res = studio.run_step(self.project, self.conn.pk,
                              "insert into orders values ('a9', 'NEW', 1); select count(*) from orders;")
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result']['rows'], [[3]])
        self.assertEqual(self.count_orders(), 3)


class FinderTests(TestCase):
    """Runs real queries against a temporary SQLite file, like StudioFlowTests."""

    def setUp(self):
        self.project = Project.objects.create(name='P')
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        db = sqlite3.connect(self.path)
        db.executescript(
            "CREATE TABLE users (user_id INTEGER, username TEXT, email TEXT);"
            "CREATE TABLE orders (order_id INTEGER, user_id INTEGER, note TEXT);"
            "CREATE TABLE logs (id INTEGER, message TEXT);"
            "INSERT INTO users VALUES (1, 'baignova', 'b@x.com'), (2, 'other', 'o@x.com');"
            "INSERT INTO orders VALUES (10, 1, 'baignova'), (11, 2, 'x');"
            "INSERT INTO logs VALUES (1, 'nothing about it');")
        db.commit()
        db.close()
        self.conn = DbConnection.objects.create(project=self.project, name='local', db_type='sqlite', database=self.path)

    def tearDown(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def test_split_terms_trims_dedupes_and_caps(self):
        self.assertEqual(finder.split_terms(' a, b ,a, , c'), ['a', 'b', 'c'])
        self.assertEqual(finder.split_terms(''), [])
        self.assertEqual(len(finder.split_terms(','.join(str(i) for i in range(30)))), finder.MAX_TERMS)

    def test_columns_only_lists_every_table_with_any_of_those_columns(self):
        hits = finder.find([self.conn], columns=['user_id'])
        self.assertEqual(sorted(h['table'] for h in hits), ['orders', 'users'])
        self.assertTrue(all('value' not in h for h in hits))              # a pure schema lookup: no data was read
        self.assertEqual(len(finder.find([self.conn], columns=['USER_ID'])), 2)      # case-insensitive
        self.assertEqual(finder.find([self.conn], columns=['nope']), [])
        self.assertEqual(finder.find([self.conn]), [])                     # nothing given at all

    def test_several_column_names_together_are_ORd(self):
        hits = finder.find([self.conn], columns=['user_id', 'message'])
        self.assertEqual(sorted((h['table'], h['column']) for h in hits),
                         [('logs', 'message'), ('orders', 'user_id'), ('users', 'user_id')])

    def test_column_ops_and_requires_every_column_in_the_same_table(self):
        """user_id AND username together - only a table with BOTH qualifies, not one with just user_id."""
        hits = finder.find([self.conn], columns=['user_id', 'username'], column_ops=['and'])
        self.assertEqual({h['table'] for h in hits}, {'users'})
        self.assertEqual(sorted(h['column'] for h in hits), ['user_id', 'username'])
        # orders has user_id but not username, so with 'and' it is skipped entirely
        self.assertEqual(finder.find([self.conn], columns=['user_id', 'nope'], column_ops=['and']), [])

    def test_column_ops_mix_or_and_and_per_gap(self):
        """('user_id' OR 'message') AND 'note' - a per-gap chain, not one single mode for the whole list.
        users/logs only satisfy the OR half, not the AND with 'note', so they must not qualify; orders has
        both user_id and note, so it must."""
        hits = finder.find([self.conn], columns=['user_id', 'message', 'note'], column_ops=['or', 'and'])
        self.assertEqual({h['table'] for h in hits}, {'orders'})
        self.assertEqual(sorted(h['column'] for h in hits), ['note', 'user_id'])

    def test_columns_refreshes_an_unloaded_schema_itself(self):
        self.assertIsNone(self.conn.schema_loaded_at)
        self.assertTrue(finder.find([self.conn], columns=['user_id']))
        self.conn.refresh_from_db()
        self.assertIsNotNone(self.conn.schema_loaded_at)

    def test_value_only_names_the_column_it_matched_in_every_table(self):
        hits = finder.find([self.conn], values=['BAIGNOVA'])
        by_table = {(h['table'], h['column']): h['value'] for h in hits}
        self.assertEqual(by_table.get(('users', 'username')), 'baignova')
        self.assertEqual(by_table.get(('orders', 'note')), 'baignova')
        self.assertNotIn('logs', {h['table'] for h in hits})

    def test_value_only_without_full_row_brings_no_row(self):
        hits = finder.find([self.conn], values=['baignova'])
        self.assertTrue(hits)
        self.assertTrue(all('row' not in h for h in hits))

    def test_value_only_with_full_row_brings_the_matching_row(self):
        hits = finder.find([self.conn], values=['baignova'], full_row=True)
        users_hit = next(h for h in hits if h['table'] == 'users')
        self.assertEqual(users_hit['column'], 'username')
        self.assertEqual(users_hit['row']['username'], 'baignova')

    def test_value_only_numeric_compares_numeric_columns_too(self):
        hits = finder.find([self.conn], values=['1'])
        tables = {h['table'] for h in hits}
        self.assertIn('users', tables)      # user_id = 1
        self.assertIn('orders', tables)     # user_id = 1 on order 10
        self.assertIn('logs', tables)       # id = 1

    def test_columns_and_values_together_restrict_the_search_and_name_both(self):
        """The exact scenario the feature exists for: several column names AND several values at once - every
        result row must unambiguously say which column held which value."""
        hits = finder.find([self.conn], columns=['username', 'note'], values=['baignova', 'other'])
        pairs = {(h['table'], h['column'], h['value']) for h in hits}
        self.assertEqual(pairs, {('users', 'username', 'baignova'), ('users', 'username', 'other'),
                                 ('orders', 'note', 'baignova')})
        # 'message' is not in the requested columns, so logs (which only matches on 'message') is never touched
        self.assertNotIn('logs', {h['table'] for h in hits})

    def test_columns_and_values_together_with_full_row_still_brings_the_entire_row(self):
        """Restricting the search to a column must not restrict "the whole row" to just that column."""
        hits = finder.find([self.conn], columns=['username'], values=['baignova'], full_row=True)
        row = hits[0]['row']
        self.assertEqual(set(row), {'user_id', 'username', 'email'})
        self.assertEqual(row['user_id'], 1)
        self.assertEqual(row['email'], 'b@x.com')

    def test_value_ops_and_keeps_only_a_row_that_holds_every_value(self):
        """baignova AND b@x.com - users row 1 has both (in different columns), so it survives; row 2 has
        neither. baignova AND other can never both be true in one row (different users), so nothing survives."""
        hits = finder.find([self.conn], values=['baignova', 'b@x.com'], value_ops=['and'])
        pairs = {(h['table'], h['column'], h['value']) for h in hits}
        self.assertEqual(pairs, {('users', 'username', 'baignova'), ('users', 'email', 'b@x.com')})
        self.assertEqual(finder.find([self.conn], values=['baignova', 'other'], value_ops=['and']), [])

    def test_columns_and_values_together_ignore_a_column_not_present_in_a_table(self):
        hits = finder.find([self.conn], columns=['email'], values=['b@x.com'])
        self.assertEqual([(h['table'], h['column']) for h in hits], [('users', 'email')])

    def test_skips_binary_columns(self):
        db = sqlite3.connect(self.path)
        db.execute('CREATE TABLE blobs (id INTEGER, data BLOB)')
        db.execute('INSERT INTO blobs VALUES (1, ?)', (b'baignova',))
        db.commit()
        db.close()
        schema.refresh(self.conn)
        hits = finder.find([self.conn], values=['baignova'])
        self.assertNotIn('blobs', {h['table'] for h in hits})

    def test_reports_a_connection_it_cannot_read_instead_of_failing_the_whole_search(self):
        bad = DbConnection.objects.create(project=self.project, name='bad', db_type='sqlite',
                                          database='/no/such/file/finder-test.db')
        hits = finder.find([bad], values=['baignova'])
        self.assertEqual(len(hits), 1)
        self.assertIn('error', hits[0])

    def test_empty_input_returns_nothing(self):
        self.assertEqual(finder.find([self.conn], columns=[], values=[]), [])
        self.assertEqual(finder.find([self.conn], values=['']), [])


class FinderViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        db = sqlite3.connect(self.path)
        db.executescript("CREATE TABLE users (user_id INTEGER, username TEXT);"
                         "INSERT INTO users VALUES (1, 'baignova');")
        db.commit()
        db.close()
        self.conn = DbConnection.objects.create(project=self.project, name='local', db_type='sqlite', database=self.path)

    def tearDown(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def post(self, name, data):
        return self.client.post(reverse(name), json.dumps(data), content_type='application/json')

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('db_finder')).status_code, 302)
        self.assertEqual(self.post('db_finder_search', {}).status_code, 302)

    def test_finder_page_and_data(self):
        self.assertEqual(self.client.get(reverse('db_finder')).status_code, 200)
        data = self.client.get(reverse('db_finder_data'), {'project': self.project.pk}).json()
        self.assertTrue(data['ok'])
        self.assertEqual([c['name'] for c in data['connections']], ['local'])
        self.assertTrue(data['connections'][0]['supported'])

    def test_search_endpoint_columns_only(self):
        r = self.post('db_finder_search', {'project': self.project.pk, 'connection': 'all', 'columns': 'user_id'}).json()
        self.assertTrue(r['ok'])
        self.assertEqual(r['mode'], 'schema')
        self.assertEqual(r['results'][0]['table'], 'users')
        r = self.post('db_finder_search', {'project': self.project.pk, 'connection': 'all'}).json()
        self.assertFalse(r['ok'])

    def test_search_endpoint_value_with_and_without_full_row(self):
        r = self.post('db_finder_search', {'project': self.project.pk, 'connection': 'all', 'values': 'baignova'}).json()
        self.assertTrue(r['ok'])
        self.assertEqual(r['mode'], 'value')
        self.assertNotIn('row', r['results'][0])
        r = self.post('db_finder_search', {'project': self.project.pk, 'connection': self.conn.pk, 'values': 'baignova',
                                           'full_row': True}).json()
        self.assertEqual(r['results'][0]['row']['username'], 'baignova')

    def test_search_endpoint_accepts_term_lists_and_per_gap_ops(self):
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE legal (user_id INTEGER, legal_name TEXT)")
        db.execute("INSERT INTO legal VALUES (1, 'x')")
        db.commit()
        db.close()
        r = self.post('db_finder_search', {'project': self.project.pk, 'connection': 'all',
                                           'columns': ['user_id', 'legal_name'], 'column_ops': ['and']}).json()
        self.assertTrue(r['ok'])
        self.assertEqual({x['table'] for x in r['results']}, {'legal'})

    def test_search_endpoint_columns_and_values_together(self):
        r = self.post('db_finder_search', {'project': self.project.pk, 'connection': 'all',
                                           'columns': 'username', 'values': 'baignova'}).json()
        self.assertTrue(r['ok'])
        self.assertEqual(r['results'][0]['column'], 'username')
        self.assertEqual(r['results'][0]['value'], 'baignova')


class SplitStatementsTests(TestCase):
    def test_simple_semicolon_split(self):
        """The ';' itself is dropped - most drivers (including oracledb) refuse a trailing ; on execute()."""
        self.assertEqual(split_statements("select 1; select 2;"), ['select 1', 'select 2'])
        self.assertEqual(split_statements("select 1; select 2"), ['select 1', 'select 2'])

    def test_no_semicolon_is_one_statement(self):
        self.assertEqual(split_statements("select 1\nselect 2"), ["select 1\nselect 2"])

    def test_blank_and_empty_input(self):
        self.assertEqual(split_statements(''), [])
        self.assertEqual(split_statements('   \n  '), [])
        self.assertEqual(split_statements(';;;'), [])

    def test_semicolon_inside_a_string_literal_is_not_a_split_point(self):
        stmts = split_statements("select 'a;b' as x; select 2;")
        self.assertEqual(len(stmts), 2)
        self.assertIn("'a;b'", stmts[0])

    def test_semicolon_inside_a_line_comment_is_not_a_split_point(self):
        stmts = split_statements("select 1 -- comment; with a semicolon\n; select 2;")
        self.assertEqual(len(stmts), 2)

    def test_semicolon_inside_a_block_comment_is_not_a_split_point(self):
        stmts = split_statements("select 1 /* a; b */; select 2;")
        self.assertEqual(len(stmts), 2)

    def test_plsql_block_is_kept_as_one_statement_with_its_internal_semicolons(self):
        sql = "BEGIN\n  dbms_output.put_line('hi');\n  dbms_output.put_line('bye');\nEND;\n/"
        stmts = split_statements(sql)
        self.assertEqual(len(stmts), 1)
        self.assertIn("put_line('hi')", stmts[0])
        self.assertIn("put_line('bye')", stmts[0])
        self.assertNotIn('/', stmts[0].splitlines()[-1].strip())

    def test_looks_like_several_statements(self):
        """A weak hint only (see its docstring) - it does not try to understand string literals."""
        self.assertTrue(looks_like_several_statements("select 1 from a\nselect 2 from b"))
        self.assertFalse(looks_like_several_statements("select 1 from a where b = 'x'"))


class StudioViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')

    def post(self, name, data, **kw):
        return self.client.post(reverse(name, **kw), json.dumps(data), content_type='application/json')

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('db_studio')).status_code, 302)
        self.assertEqual(self.client.post(reverse('db_studio_run'), '{}', content_type='application/json').status_code, 302)

    def test_studio_page_and_data(self):
        self.assertEqual(self.client.get(reverse('db_studio')).status_code, 200)
        data = self.client.get(reverse('db_studio_data'), {'project': self.project.pk}).json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['steps'], [])
        self.assertTrue(any(o['key'] == 'eq' for o in data['ops']))

    def test_step_save_rename_reorder_delete(self):
        r = self.post('db_step_save', {'project': self.project.pk, 'name': 'First', 'sql': 'select 1',
                                       'connection': 'all',
                                       'variables': [{'name': 'a b', 'column': 'x'}, {'name': 'ok', 'column': 'x', 'row': 0, 'keep': True}],
                                       'checks': [{'column': 'x', 'op': 'bogus'}, {'column': 'x', 'op': 'eq', 'expected': '1'}]}).json()
        self.assertTrue(r['ok'])
        s1 = r['step']
        self.assertEqual([v['name'] for v in s1['variables']], ['ok'])    # bad name dropped
        self.assertEqual(s1['variables'][0]['row'], 1)                    # row defaults to 1
        self.assertEqual(len(s1['checks']), 1)                            # bad operator dropped
        s2 = self.post('db_step_save', {'project': self.project.pk, 'name': 'Second'}).json()['step']
        self.post('db_step_save', {'project': self.project.pk, 'id': s1['id'], 'name': 'Renamed', 'sql': 'select 2'})
        self.assertEqual(DbStep.objects.get(pk=s1['id']).name, 'Renamed')
        self.post('db_step_reorder', {'ids': [s2['id'], s1['id']]})
        self.assertEqual([s.pk for s in self.project.db_steps.all()], [s2['id'], s1['id']])
        self.post('db_step_delete', {}, kwargs={'step_id': s2['id']})
        self.assertEqual(self.project.db_steps.count(), 1)

    def test_run_endpoint_rejects_writes_on_read_only_connection(self):
        c = DbConnection.objects.create(project=self.project, name='x', db_type='sqlite', database='nofile.db',
                                        options={'opt_access': 'read_only'})
        r = self.post('db_studio_run', {'project': self.project.pk, 'connection': c.pk, 'sql': 'drop table a'}).json()
        self.assertFalse(r['ok'])
        self.assertIn('Only SELECT', r['error'])

    def test_explorer_endpoints(self):
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        db = sqlite3.connect(path)
        db.execute('create table t (a int)')
        db.commit()
        db.close()
        try:
            c = DbConnection.objects.create(project=self.project, name='e', db_type='sqlite', database=path)
            data = self.client.get(reverse('db_studio_data'), {'project': self.project.pk}).json()
            self.assertEqual(len(data['categories']), 12)
            self.assertTrue(data['connections'][0]['objects']['tables'])
            self.assertFalse(data['connections'][0]['objects']['packages'])
            r = self.client.get(reverse('db_explorer_list', args=[c.pk, 'tables'])).json()
            self.assertEqual([i['name'] for i in r['items']], ['t'])
            r = self.client.get(reverse('db_explorer_list', args=[c.pk, 'packages'])).json()
            self.assertFalse(r['supported'])
            r = self.client.get(reverse('db_explorer_definition', args=[c.pk]),
                                {'category': 'tables', 'schema': 'main', 'name': 't'}).json()
            self.assertIn('create table t', r['text'].lower())
        finally:
            os.remove(path)


# ---------- Data Quality + Brain ----------
import datetime  # noqa: E402
from unittest import mock  # noqa: E402

from django.utils import timezone  # noqa: E402

from . import brain, dq  # noqa: E402
from .models import DbTableKnowledge, DqRule, DqRun  # noqa: E402


class QualityBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('qa', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='QP')
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        db = sqlite3.connect(self.path)
        db.executescript("CREATE TABLE payments (id INTEGER, status TEXT, amount REAL);"
                         "INSERT INTO payments VALUES (1,'PAID',10),(2,'PAID',-5),(3,'OPEN',-20);")
        db.commit()
        db.close()
        self.conn = DbConnection.objects.create(project=self.project, name='dq-db', db_type='sqlite', database=self.path)

    def tearDown(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def rule(self, **kw):
        base = dict(project=self.project, connection=self.conn, name='No negative amount',
                    sql='SELECT id, amount FROM payments WHERE amount < 0', schedule='daily')
        base.update(kw)
        return DqRule.objects.create(**base)

    def set_amounts(self, sql):
        db = sqlite3.connect(self.path)
        db.execute(sql)
        db.commit()
        db.close()

    def fix_data(self):
        self.set_amounts('UPDATE payments SET amount = ABS(amount)')


class DqRunTests(QualityBase):
    def test_failing_rule_records_run_and_sample(self):
        r = self.rule()
        run = dq.run_rule(r, send=False)
        r.refresh_from_db()
        self.assertEqual((run.status, run.violations), ('fail', 2))
        self.assertEqual(run.columns, ['id', 'amount'])
        self.assertEqual(run.sample, [[2, -5.0], [3, -20.0]])
        self.assertEqual((r.last_status, r.last_violations), ('fail', 2))
        self.assertIsNotNone(r.next_run_at)
        self.fix_data()
        self.assertEqual(dq.run_rule(r, send=False).status, 'pass')
        self.assertEqual(r.runs.count(), 2)

    def test_expectations(self):
        r = self.rule(expect='has_rows', sql='SELECT * FROM payments WHERE amount > 1000')
        self.assertEqual(dq.run_rule(r, send=False).status, 'fail')
        r = self.rule(name='count', expect='zero', sql='SELECT COUNT(*) FROM payments WHERE amount < 0')
        run = dq.run_rule(r, send=False)
        self.assertEqual((run.status, run.violations), ('fail', 2))
        self.fix_data()
        self.assertEqual(dq.run_rule(r, send=False).status, 'pass')

    def test_rule_can_never_write_even_on_a_read_write_connection(self):
        r = self.rule(sql='DELETE FROM payments')
        run = dq.run_rule(r, send=False)
        self.assertEqual(run.status, 'error')
        db = sqlite3.connect(self.path)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM payments').fetchone()[0], 3)
        db.close()

    def test_email_only_when_rule_starts_failing(self):
        r = self.rule(notify_emails='qa@example.com')
        with mock.patch('apitesting.mail.send_mail') as sent:
            dq.run_rule(r)
            r.refresh_from_db()
            dq.run_rule(r)                       # still failing: no second mail
            self.assertEqual(sent.call_count, 1)
            self.assertIn('No negative amount', sent.call_args[0][1])
            self.fix_data()
            r.refresh_from_db()
            dq.run_rule(r)                       # clean
            r.refresh_from_db()
            self.set_amounts('UPDATE payments SET amount = -1 WHERE id = 1')
            dq.run_rule(r)                       # failing again after a clean run: mail again
            self.assertEqual(sent.call_count, 2)

    def test_next_run(self):
        now = timezone.now()
        r = self.rule(schedule='hourly')
        self.assertEqual(dq.next_run(r, now), now + datetime.timedelta(hours=1))
        r.schedule = 'manual'
        self.assertIsNone(dq.next_run(r, now))
        r.schedule, r.run_at = 'daily', datetime.time(6, 0)
        due = dq.next_run(r, now)
        self.assertGreater(due, now)
        self.assertLessEqual(due - now, datetime.timedelta(days=1))
        self.assertEqual(timezone.localtime(due).strftime('%H:%M'), '06:00')

    def test_tick_runs_only_due_enabled_rules(self):
        now = timezone.now()
        past = now - datetime.timedelta(minutes=1)
        due = self.rule(name='due', next_run_at=past)
        self.rule(name='later', next_run_at=now + datetime.timedelta(hours=2))
        self.rule(name='manual', schedule='manual', next_run_at=past)
        self.rule(name='off', enabled=False, next_run_at=past)
        made = dq.tick(now)
        self.assertEqual([m.rule for m in made], [due])
        due.refresh_from_db()
        self.assertGreater(due.next_run_at, now)
        self.assertEqual(dq.tick(now), [])        # not run twice


class BrainTests(QualityBase):
    def learn_from(self, sql, times=2):
        schema.refresh(self.conn)
        for _ in range(times):
            res = studio.run_step(self.project, self.conn.pk, sql)
            self.assertTrue(res['ok'], res)

    def test_learns_columns_and_suggests_rules(self):
        self.learn_from('select id, status, amount from payments', times=3)
        k = DbTableKnowledge.objects.get(table_name='payments')
        self.assertEqual(k.query_count, 3)
        self.assertEqual(k.columns['AMOUNT']['min'], -20)
        self.assertTrue(k.columns['AMOUNT']['numeric'])
        found = {s['title']: s for s in brain.suggestions(self.project)}
        self.assertIn('AMOUNT must not be negative', found)
        self.assertEqual(found['AMOUNT must not be negative']['severity'], 'high')
        self.assertIn('amount < 0', found['AMOUNT must not be negative']['sql'].lower())
        self.assertIn('payments', found['AMOUNT must not be negative']['table'])

    def test_suggestion_disappears_once_the_rule_exists(self):
        self.learn_from('select id, amount from payments')
        s = next(x for x in brain.suggestions(self.project) if x['title'].startswith('AMOUNT'))
        self.rule(name=s['title'], sql=s['sql'], source_key=s['key'])
        self.assertFalse([x for x in brain.suggestions(self.project) if x['key'] == s['key']])

    def test_suggestion_hidden_when_a_rule_with_the_same_sql_was_written_by_hand(self):
        self.learn_from('select id, amount from payments')
        s = next(x for x in brain.suggestions(self.project) if x['title'].startswith('AMOUNT'))
        self.rule(name='my own', sql=s['sql'].lower().replace(' where ', '  WHERE '))
        self.assertFalse([x for x in brain.suggestions(self.project) if x['key'] == s['key']])

    def test_suggested_sql_really_finds_the_bad_rows(self):
        self.learn_from('select id, amount from payments')
        s = next(x for x in brain.suggestions(self.project) if x['title'].startswith('AMOUNT'))
        rule = self.rule(name=s['title'], sql=s['sql'])
        self.assertEqual(dq.run_rule(rule, send=False).violations, 2)

    def test_explain_run_mentions_the_values(self):
        rule = self.rule()
        first = dq.run_rule(rule, send=False)
        text = ' '.join(brain.explain_run(rule, first))
        self.assertIn('2 row(s) break this rule', text)
        self.assertIn('payments', text)
        self.assertIn('all negative', text)
        self.fix_data()
        clean = dq.run_rule(rule, send=False)
        self.assertIn('last failed', ' '.join(brain.explain_run(rule, clean)))

    def test_learning_failure_never_breaks_a_run(self):
        with mock.patch.object(brain, '_learn', side_effect=RuntimeError('boom')):
            res = studio.run_step(self.project, self.conn.pk, 'select * from payments')
        self.assertTrue(res['ok'])


class QualityViewTests(QualityBase):
    def post(self, name, data, **kw):
        return self.client.post(reverse(name, **kw), json.dumps(data), content_type='application/json')

    def payload(self, **kw):
        base = {'project': self.project.pk, 'connection': self.conn.pk, 'name': 'R1',
                'sql': 'SELECT * FROM payments WHERE amount < 0', 'schedule': 'daily', 'run_at': '07:30',
                'severity': 'high', 'notify_emails': 'a@example.com'}
        base.update(kw)
        return base

    def test_login_required_and_page(self):
        self.assertEqual(self.client.get(reverse('db_quality')).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('db_quality')).status_code, 302)

    def test_save_validates(self):
        self.assertEqual(self.post('db_quality_save', self.payload(sql='delete from payments')).status_code, 400)
        self.assertEqual(self.post('db_quality_save', self.payload(notify_emails='nope')).status_code, 400)
        self.assertEqual(self.post('db_quality_save', self.payload(name='')).status_code, 400)
        ok = self.post('db_quality_save', self.payload()).json()
        self.assertTrue(ok['ok'])
        self.assertEqual(ok['rule']['run_at'], '07:30')
        self.assertTrue(ok['rule']['next_run_at'])
        self.assertEqual(self.post('db_quality_save', self.payload()).status_code, 400)   # duplicate name

    def test_run_delete_and_data(self):
        rid = self.post('db_quality_save', self.payload()).json()['rule']['id']
        data = self.post('db_quality_run', {}, kwargs={'rule_id': rid}).json()
        self.assertEqual(data['rule']['last_status'], 'fail')
        self.assertTrue(data['rule']['explain'])
        listing = self.client.get(reverse('db_quality_data'), {'project': self.project.pk}).json()
        self.assertEqual(len(listing['rules']), 1)
        self.assertEqual(listing['rules'][0]['history'][0]['violations'], 2)
        self.post('db_quality_delete', {}, kwargs={'rule_id': rid})
        self.assertEqual(DqRule.objects.count(), 0)
        self.assertEqual(DqRun.objects.count(), 0)


# ---------- Query Manager ----------
from . import qm_adapters, qm_analysis, qm_session  # noqa: E402
from .models import QmEvent, QmSession  # noqa: E402


class AdapterTests(TestCase):
    def test_redact_hides_literals(self):
        text = qm_adapters.redact("SELECT * FROM users WHERE name = 'Ali O''Neil' AND id = 42 AND x = :1 AND tel = '0300-1'")
        self.assertNotIn('Ali', text)
        self.assertNotIn('42', text)
        self.assertNotIn('0300', text)
        self.assertIn(':1', text)                 # bind placeholders stay
        self.assertEqual(qm_adapters.redact('select  1\n from   t'), 'select ? from t')

    def test_classify(self):
        self.assertEqual(qm_adapters.classify('INSERT INTO gha (id) VALUES (1)'), ('INSERT', ['GHA']))
        op, tables = qm_adapters.classify('select a from s.t1 x join t2 y on x.i=y.i')
        self.assertEqual((op, tables), ('SELECT', ['S.T1', 'T2']))
        self.assertEqual(qm_adapters.classify('with a as (select 1 from dual) select * from a')[0], 'SELECT')
        self.assertEqual(qm_adapters.classify('delete from t where x=1'), ('DELETE', ['T']))
        self.assertEqual(qm_adapters.classify('begin p(); end;')[0], 'PLSQL')

    def test_poller_mapping_and_hints(self):
        for t in ('oracle', 'postgresql', 'mysql', 'mariadb', 'sqlserver'):
            self.assertTrue(qm_adapters.hint_for(t))
        self.assertNotIn('sqlite', qm_adapters.POLLERS)


class FakePoller(qm_adapters.Poller):
    """Cumulative counters like V$SQL, fed from the test."""
    source = 'fake'

    def __init__(self, record=None):
        super().__init__(record, '')
        self.rows = []
        self.fail_connect = False
        self.closed = False

    def connect(self):
        if self.fail_connect:
            raise RuntimeError('ORA-00942: table or view does not exist')

    def fetch(self, priming):
        return list(self.rows)

    def close(self):
        self.closed = True


class DeltaPollerTests(TestCase):
    def row(self, key, sql, executions, ms=10.0, rows=0):
        return {'key': key, 'sql': sql, 'executions': executions, 'ms': ms, 'rows': rows, 'schema': 'APP'}

    def test_only_new_executions_are_reported(self):
        p = FakePoller()
        p.rows = [self.row('a', 'select * from t where id = 1', 5, 50.0, 5)]
        p.prime()
        self.assertEqual(p.poll(), [])                                   # nothing happened since the baseline
        p.rows = [self.row('a', 'select * from t where id = 1', 8, 110.0, 8)]
        (ev,) = p.poll()
        self.assertEqual((ev['executions'], ev['rows'], ev['precision']), (3, 3, 'delta'))
        self.assertAlmostEqual(ev['ms'], 20.0)                           # (110 - 50) / 3
        self.assertEqual(ev['sql'], 'select * from t where id = ?')      # literals hidden
        self.assertEqual(p.poll(), [])                                   # counters did not move again

    def test_new_statement_counts_all_its_executions_and_noise_is_skipped(self):
        p = FakePoller()
        p.prime()
        p.rows = [self.row('n', 'insert into gha values (1)', 2), self.row('v', 'select * from v$sql', 9),
                  self.row('p', 'select * from pg_stat_statements', 9)]
        events = p.poll()
        self.assertEqual([(e['op'], e['executions']) for e in events], [('INSERT', 2)])

    def test_individual_mode_reports_each_statement_once(self):
        p = FakePoller()
        p.precision = 'individual'
        p.rows = [self.row((1, 1), 'select 1 from t', 1)]
        self.assertEqual(len(p.poll()), 1)
        self.assertEqual(p.poll(), [])
        p.rows.append(self.row((1, 2), 'update t set a = 1', 1))
        self.assertEqual([e['op'] for e in p.poll()], ['UPDATE'])


class FakeDriver:
    def __init__(self, on_pump=None, start_error=None):
        self.emit = None
        self.pumps = 0
        self.on_pump = on_pump
        self.start_error = start_error
        self.closed = False
        self.logged_in_with = None

    def start(self, url, emit):
        if self.start_error:
            raise self.start_error
        self.emit = emit
        emit('ui', {'action': 'open page', 'target': '/', 'page': '/'})

    def login(self, username, password):
        self.logged_in_with = (username, password)
        return True

    def pump(self, ms):
        self.pumps += 1
        if self.on_pump:
            self.on_pump(self)

    def alive(self):
        return self.pumps < 3

    def close(self):
        self.closed = True


class RunnerTests(QualityBase):
    def make(self):
        return QmSession.objects.create(project=self.project, connection=self.conn, app_url='https://app.example')

    def run_runner(self, session, driver, poller):
        pollers = poller if isinstance(poller, list) else [poller]
        runner = qm_session.SessionRunner(session.pk, driver, pollers)
        runner.run()                          # same thread: keeps the test database transaction
        session.refresh_from_db()
        return runner

    def test_records_ui_api_and_sql_in_order_and_stops(self):
        s = self.make()
        poller = FakePoller(self.conn)
        poller.prime = lambda: None

        def act(driver):
            if driver.pumps == 1:
                driver.emit('ui', {'action': 'click', 'target': 'Save', 'tag': 'button', 'page': '/gha'})
                driver.emit('api', {'method': 'POST', 'url': '/api/gha', 'status': 201, 'ms': 40})
                poller.rows = [{'key': 'k', 'sql': "insert into gha(name) values ('x')", 'executions': 1, 'ms': 5.0,
                                'rows': 1, 'schema': 'APP'}]
        driver = FakeDriver(on_pump=act)
        self.run_runner(s, driver, poller)
        self.assertEqual(s.status, 'stopped')
        self.assertIsNotNone(s.ended_at)
        self.assertTrue(driver.closed and poller.closed)
        kinds = [e.kind for e in s.events.all()]
        self.assertEqual(kinds[:2], ['ui', 'info'])
        self.assertIn('api', kinds)
        self.assertEqual(kinds.count('sql'), 1)
        sql = s.events.get(kind='sql').data
        self.assertEqual((sql['op'], sql['tables']), ('INSERT', ['GHA']))
        self.assertEqual(sql['database'], 'dq-db')
        self.assertIn('Watching dq-db', s.events.get(kind='info').data['text'])
        self.assertIsNone(driver.logged_in_with)         # the tester logs in; BaigNova never types credentials

    def test_database_without_access_gives_a_clear_error_and_hint(self):
        s = self.make()
        self.conn.db_type = 'oracle'
        poller = FakePoller(self.conn)
        poller.fail_connect = True
        self.run_runner(s, FakeDriver(), poller)
        self.assertEqual(s.status, 'stopped')            # browser side still runs
        notes = ' '.join(e.data['text'] for e in s.events.filter(kind='info'))
        self.assertIn('cannot read the query activity', notes)
        self.assertNotIn('ORA-00942', notes)             # short message, no raw Oracle text
        fixes = [e.data.get('fix') for e in s.events.filter(kind='info') if e.data.get('fix')]
        self.assertEqual(fixes, ['GRANT SELECT ON SYS.V_$SQL TO ' + (self.conn.username or '<user>') + ';'])

    def test_browser_start_failure_is_an_error_not_a_crash(self):
        s = self.make()
        poller = FakePoller(self.conn)
        poller.prime = lambda: None
        self.run_runner(s, FakeDriver(start_error=qm_session.QmError('Chrome or Edge could not be started')), poller)
        self.assertEqual((s.status, s.error), ('error', 'Chrome or Edge could not be started'))

    def test_stop_flag_ends_the_loop(self):
        s = self.make()
        poller = FakePoller(self.conn)
        poller.prime = lambda: None
        driver = FakeDriver()
        driver.alive = lambda: True
        runner = qm_session.SessionRunner(s.pk, driver, [poller])
        driver.on_pump = lambda d: runner.stop()
        runner.run()
        s.refresh_from_db()
        self.assertEqual(s.status, 'stopped')

    def other_connection(self):
        return DbConnection.objects.create(project=self.project, name='second-db', db_type='oracle', host='h',
                                           port=1521, database='S')

    def test_all_databases_are_watched_together_and_events_name_their_database(self):
        s = QmSession.objects.create(project=self.project, connection=None, app_url='https://app.example')
        one, two = FakePoller(self.conn), FakePoller(self.other_connection())
        for p in (one, two):
            p.prime = lambda: None

        def act(driver):
            if driver.pumps == 1:
                one.rows = [{'key': 'a', 'sql': 'select * from city', 'executions': 1, 'ms': 2.0, 'rows': 1, 'schema': 'APP'}]
                two.rows = [{'key': 'b', 'sql': 'update audit set x = 1', 'executions': 1, 'ms': 3.0, 'rows': 1, 'schema': 'APP'}]
        self.run_runner(s, FakeDriver(on_pump=act), [one, two])
        got = {e.data['database']: e.data['op'] for e in s.events.filter(kind='sql')}
        self.assertEqual(got, {'dq-db': 'SELECT', 'second-db': 'UPDATE'})
        self.assertEqual(s.status, 'stopped')

    def test_one_unreadable_database_does_not_stop_the_others(self):
        s = QmSession.objects.create(project=self.project, connection=None, app_url='https://app.example')
        good, bad = FakePoller(self.conn), FakePoller(self.other_connection())
        good.prime = lambda: None
        bad.fail_connect = True
        self.run_runner(s, FakeDriver(), [good, bad])
        self.assertEqual(s.status, 'stopped')
        notes = ' '.join(e.data['text'] for e in s.events.filter(kind='info'))
        self.assertIn('second-db', notes)
        self.assertIn('Watching dq-db', notes)

    def test_classify_reads_real_sql_structure(self):
        op, tables = qm_adapters.classify('WITH r AS (SELECT * FROM hms.orders o JOIN hms.items i ON i.oid = o.id) SELECT * FROM r', 'oracle')
        self.assertEqual(op, 'SELECT')
        self.assertEqual(tables, ['HMS.ORDERS', 'HMS.ITEMS'])            # the CTE name "r" is not a table
        self.assertEqual(qm_adapters.classify("insert into gha (id) values (1)")[0:2], ('INSERT', ['GHA']))
        self.assertEqual(qm_adapters.classify('update a set x = (select max(y) from b)')[1], ['A', 'B'])   # subquery table found
        self.assertEqual(qm_adapters.classify('delete from "S"."T" where id = 1')[0], 'DELETE')
        self.assertEqual(qm_adapters.classify('merge into t using s on (t.id = s.id) when matched then update set t.a = s.a', 'oracle')[0], 'MERGE')
        self.assertEqual(qm_adapters.classify('create table z (a int)')[0], 'DDL')

    def test_classify_falls_back_when_sql_cannot_be_parsed(self):
        self.assertEqual(qm_adapters.classify('BEGIN pkg.run(:1); END;')[0], 'PLSQL')
        self.assertEqual(qm_adapters.classify('')[0], 'OTHER')
        self.assertEqual(qm_adapters.classify('select * from from broken (')[0], 'SELECT')

    def test_missing_privilege_gives_a_short_message_and_the_grant(self):
        self.conn.db_type, self.conn.username = 'oracle', 'QA_USER'
        text, fix = qm_adapters.describe_failure(self.conn, Exception('ORA-00942: table or view "SYS"."V_$SQL" does not exist'))
        self.assertEqual(fix, 'GRANT SELECT ON SYS.V_$SQL TO QA_USER;')
        self.assertIn('QA_USER', text)
        self.assertLess(len(text), 120)
        text, fix = qm_adapters.describe_failure(self.conn, Exception('timeout expired'))
        self.assertEqual(fix, '')
        self.assertIn('timeout expired', text)

    def test_all_databases_unreadable_still_records_the_browser_side(self):
        s = QmSession.objects.create(project=self.project, connection=None, app_url='https://app.example')
        bad = FakePoller(self.conn)
        bad.fail_connect = True
        driver = FakeDriver()
        self.run_runner(s, driver, [bad])
        self.assertEqual(s.status, 'stopped')                     # not an error: UI actions and API calls are still captured
        self.assertIsNotNone(driver.emit)                         # the browser was started
        notes = ' '.join(e.data['text'] for e in s.events.filter(kind='info'))
        self.assertIn('Browser only', notes)
        self.assertIn('dq-db', notes)

    def test_pollers_for_all_skips_unsupported_databases(self):
        self.other_connection()                  # oracle is supported, the sqlite one is not
        s = QmSession.objects.create(project=self.project, connection=None, app_url='https://app.example')
        self.assertEqual([p.c.name for p in qm_session.pollers_for(s)], ['second-db'])
        only_sqlite = QmSession.objects.create(project=self.project, connection=self.conn, app_url='https://a.example')
        with self.assertRaises(qm_session.QmError):
            qm_session.pollers_for(only_sqlite)

    def test_flush_and_set_work_even_when_playwright_marks_this_thread_as_having_a_running_loop(self):
        """A real bug: Playwright's sync API leaves this thread marked as having a 'running' asyncio loop after
        each of its own calls (its own bookkeeping, nothing to do with Django). Django's ORM would otherwise
        mistake that marker for a real async context and refuse every query with SynchronousOnlyOperation - this
        is why qm_session sets DJANGO_ALLOW_ASYNC_UNSAFE. django.utils.asyncio.get_running_loop is patched (not
        the real asyncio module) so this only simulates Django's own check, without touching any real event loop
        state that the test database connection could get confused by."""
        s = self.make()
        runner = qm_session.SessionRunner(s.pk, FakeDriver(), [])
        runner.emit('info', {'text': 'hi'})
        with mock.patch('django.utils.asyncio.get_running_loop', return_value=object()):
            runner.flush()
            runner._set(status='running')
        s.refresh_from_db()
        self.assertEqual(s.status, 'running')
        self.assertEqual(s.events.count(), 1)

    def test_django_allow_async_unsafe_is_turned_on_for_playwright_threads(self):
        self.assertEqual(os.environ.get('DJANGO_ALLOW_ASYNC_UNSAFE'), 'true')

    def test_orphan_sessions_are_closed(self):
        s = self.make()
        s.status = 'running'
        s.save()
        qm_session.mark_orphans()
        s.refresh_from_db()
        self.assertEqual(s.status, 'stopped')
        self.assertIn('restarted', s.error)

    def test_safe_url_drops_query_values(self):
        self.assertEqual(qm_session.safe_url('https://a.b/api/x?token=abc&id=5'), '/api/x?token=*&id=*')
        self.assertEqual(qm_session.safe_url('https://a.b'), '/')

    def test_goto_error_explains_known_network_failures_in_plain_words(self):
        url = 'https://qa-app.acs.gov.pk/backoffice-client'
        exc = Exception('Page.goto: net::ERR_CONNECTION_TIMED_OUT at ' + url + '\nCall log:\n- navigating to "' + url + '"')
        msg = qm_session._goto_error(exc, url)
        self.assertIn('qa-app.acs.gov.pk', msg)
        self.assertIn('timed out', msg)
        self.assertIn('not a BaigNova', msg)
        self.assertIn(url, msg)                        # tells them to try the same address in their own browser

    def test_goto_error_covers_dns_refused_and_cert_failures(self):
        url = 'https://x.example/'
        self.assertIn('could not be resolved', qm_session._goto_error(Exception('net::ERR_NAME_NOT_RESOLVED'), url))
        self.assertIn('refused', qm_session._goto_error(Exception('net::ERR_CONNECTION_REFUSED'), url))
        self.assertIn('certificate', qm_session._goto_error(Exception('net::ERR_CERT_AUTHORITY_INVALID'), url))

    def test_goto_error_covers_a_plain_timeout_without_a_net_code(self):
        msg = qm_session._goto_error(Exception('Timeout 45000ms exceeded.'), 'https://x.example/')
        self.assertIn('did not finish loading in time', msg)

    def test_goto_error_returns_none_for_an_unrecognised_failure(self):
        self.assertIsNone(qm_session._goto_error(Exception('something else entirely'), 'https://x.example/'))

    def test_default_chrome_profile_missing_when_no_local_appdata(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(qm_session.default_chrome_profile())

    def test_default_chrome_profile_missing_when_folder_does_not_exist(self):
        with mock.patch.dict(os.environ, {'LOCALAPPDATA': '/no/such/place/zzz'}):
            self.assertIsNone(qm_session.default_chrome_profile())

    def test_default_chrome_profile_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, 'Google', 'Chrome', 'User Data'))
            with mock.patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                self.assertEqual(qm_session.default_chrome_profile(), os.path.join(tmp, 'Google', 'Chrome', 'User Data'))

    def test_profile_option_refuses_when_no_profile_can_be_found(self):
        driver = qm_session.PlaywrightDriver(headless=True, use_profile=True)
        with mock.patch.object(qm_session, 'default_chrome_profile', return_value=None):
            with self.assertRaises(qm_session.QmError) as ctx:
                driver.start('https://x.example/', lambda *a: None)
        self.assertIn('Could not find your Chrome profile', str(ctx.exception))

    def test_profile_option_refuses_when_chrome_already_has_it_open(self):
        driver = qm_session.PlaywrightDriver(headless=True, use_profile=True)
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, 'Google', 'Chrome', 'User Data'))
            open(os.path.join(tmp, 'Google', 'Chrome', 'User Data', 'SingletonLock'), 'w').close()
            with mock.patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                with self.assertRaises(qm_session.QmError) as ctx:
                    driver.start('https://x.example/', lambda *a: None)
        self.assertIn('close every Chrome window', str(ctx.exception))

    def test_profile_option_launches_a_persistent_context_on_the_found_profile(self):
        driver = qm_session.PlaywrightDriver(headless=True, use_profile=True)
        fake_context, fake_page, fake_pw = mock.Mock(), mock.Mock(), mock.Mock()
        fake_context.new_page.return_value = fake_page
        fake_context.browser = None
        fake_page.goto.side_effect = Exception('net::ERR_CONNECTION_TIMED_OUT')
        fake_pw.chromium.launch_persistent_context.return_value = fake_context
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, 'Google', 'Chrome', 'User Data'))
            with mock.patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                with mock.patch('playwright.sync_api.sync_playwright', return_value=mock.Mock(start=lambda: fake_pw)):
                    with self.assertRaises(qm_session.QmError):
                        driver.start('https://x.example/', lambda *a: None)
        self.assertEqual(fake_pw.chromium.launch_persistent_context.call_args.kwargs.get('channel'), 'chrome')
        self.assertIsNone(driver.browser)                  # persistent context has no separate Browser object
        self.assertFalse(driver.alive())                   # page.is_closed() on a Mock is truthy-mock -> alive() must not crash

    def test_cdp_ready_false_when_nothing_is_listening(self):
        self.assertFalse(qm_session.cdp_ready())

    def test_cdp_ready_true_when_the_debug_port_answers(self):
        with mock.patch('urllib.request.urlopen', return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)):
            self.assertTrue(qm_session.cdp_ready())

    def test_profile_option_attaches_to_an_already_shared_chrome_over_cdp_instead_of_a_new_window(self):
        """When Chrome is already running with remote debugging on, the session must reuse it (a new tab), never
        try to open a second window on the same profile."""
        driver = qm_session.PlaywrightDriver(headless=True, use_profile=True)
        fake_context, fake_page, fake_browser, fake_pw = mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()
        fake_browser.contexts = [fake_context]
        fake_context.new_page.return_value = fake_page
        fake_page.goto.return_value = None
        fake_pw.chromium.connect_over_cdp.return_value = fake_browser
        with mock.patch.object(qm_session, 'cdp_ready', return_value=True):
            with mock.patch('playwright.sync_api.sync_playwright', return_value=mock.Mock(start=lambda: fake_pw)):
                driver.start('https://x.example/', lambda *a: None)
        fake_pw.chromium.connect_over_cdp.assert_called_once_with('http://127.0.0.1:9222')
        fake_pw.chromium.launch_persistent_context.assert_not_called()
        self.assertTrue(driver.attached)
        self.assertIs(driver.browser, fake_browser)

    def test_closing_an_attached_driver_only_closes_its_own_tab_never_the_browser(self):
        driver = qm_session.PlaywrightDriver(headless=True, use_profile=True)
        driver.attached = True
        driver.page, driver.browser, driver.context, driver.pw = mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()
        driver.close()
        driver.page.close.assert_called_once()
        driver.pw.stop.assert_called_once()
        driver.browser.close.assert_not_called()
        driver.context.close.assert_not_called()

    def test_launch_chrome_with_debugging_refuses_without_a_found_profile(self):
        with mock.patch.object(qm_session, 'default_chrome_profile', return_value=None):
            with self.assertRaises(qm_session.QmError) as ctx:
                qm_session.launch_chrome_with_debugging()
        self.assertIn('Could not find your Chrome profile', str(ctx.exception))

    def test_launch_chrome_with_debugging_refuses_while_chrome_is_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, 'Google', 'Chrome', 'User Data'))
            open(os.path.join(tmp, 'Google', 'Chrome', 'User Data', 'SingletonLock'), 'w').close()
            with mock.patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                with self.assertRaises(qm_session.QmError) as ctx:
                    qm_session.launch_chrome_with_debugging()
        self.assertIn('Close every Chrome window', str(ctx.exception))

    def test_launch_chrome_with_debugging_starts_chrome_with_the_debug_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = os.path.join(tmp, 'Google', 'Chrome', 'User Data')
            os.makedirs(profile)
            chrome_exe = os.path.join(tmp, 'chrome.exe')
            open(chrome_exe, 'w').close()
            with mock.patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                with mock.patch.object(qm_session, '_find_chrome_exe', return_value=chrome_exe):
                    with mock.patch('subprocess.Popen') as popen:
                        qm_session.launch_chrome_with_debugging()
        args = popen.call_args.args[0]
        self.assertEqual(args[0], chrome_exe)
        self.assertIn('--remote-debugging-port=9222', args)
        self.assertIn(f'--user-data-dir={profile}', args)

    def test_playwright_driver_wraps_a_failed_navigation_as_a_clear_qmerror(self):
        """start() itself turns a Page.goto network failure into the plain-words QmError (not a raw Playwright trace)."""
        driver = qm_session.PlaywrightDriver(headless=True)
        fake_context, fake_page, fake_browser, fake_pw = mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()
        fake_browser.new_context.return_value = fake_context
        fake_context.new_page.return_value = fake_page
        fake_page.goto.side_effect = Exception('Page.goto: net::ERR_CONNECTION_TIMED_OUT at https://x.example/')
        fake_pw.chromium.launch.return_value = fake_browser
        with mock.patch('playwright.sync_api.sync_playwright', return_value=mock.Mock(start=lambda: fake_pw)):
            with self.assertRaises(qm_session.QmError) as ctx:
                driver.start('https://x.example/', lambda *a: None)
        self.assertIn('timed out', str(ctx.exception))
        self.assertIn('not a BaigNova', str(ctx.exception))


class AnalysisTests(QualityBase):
    def setUp(self):
        super().setUp()
        self.s = QmSession.objects.create(project=self.project, connection=self.conn, app_url='https://a.example', slow_ms=500)
        self.t0 = timezone.now()

    def add(self, kind, seconds, **data):
        return QmEvent.objects.create(session=self.s, kind=kind, at=self.t0 + datetime.timedelta(seconds=seconds), data=data)

    def sql(self, seconds, text, op='SELECT', tables=('T',), executions=1, ms=5.0):
        return self.add('sql', seconds, sql=text, op=op, tables=list(tables), executions=executions, ms=ms, rows=1,
                        source='fake', precision='delta', schema='APP')

    def test_groups_by_action_and_summarises_tables(self):
        self.add('ui', 0, action='click', target='Create GHA', page='/gha')
        self.add('api', 1, method='POST', url='/api/gha', status=201, ms=30)
        self.sql(1, 'insert into gha values (?)', 'INSERT', ['GHA'])
        self.sql(2, 'insert into gha_scope values (?)', 'INSERT', ['GHA_SCOPE'])
        self.sql(2, 'select * from gha where id = ?', 'SELECT', ['GHA'])
        self.add('ui', 30, action='click', target='Back', page='/gha')
        self.sql(31, 'select * from menu', 'SELECT', ['MENU'])
        built = qm_analysis.build(self.s, list(self.s.events.all()))
        first, second = built['actions']
        self.assertEqual(first['label'], 'click "Create GHA"')
        self.assertEqual(len(first['api']), 1)
        self.assertEqual(first['summary']['tables_written'], ['GHA', 'GHA_SCOPE'])
        self.assertEqual(first['summary']['tables_read'], ['GHA'])
        self.assertEqual(second['summary']['queries'], 1)
        self.assertEqual((built['totals']['queries'], built['totals']['writes']), (4, 2))

    def test_statements_long_after_an_action_are_background(self):
        self.add('ui', 0, action='click', target='Open', page='/')
        self.sql(100, 'select * from audit', tables=['AUDIT'])
        built = qm_analysis.build(self.s, list(self.s.events.all()))
        self.assertEqual(built['actions'][0]['id'], 0)
        self.assertIn('background', built['actions'][0]['label'])

    def test_slow_and_repeated_findings(self):
        self.add('ui', 0, action='click', target='Search', page='/')
        self.sql(1, 'select * from big', ms=900.0, tables=['BIG'])
        self.sql(1, 'select name from city where id = ?', executions=7, tables=['CITY'])
        kinds = {f['type'] for f in qm_analysis.build(self.s, list(self.s.events.all()))['findings']}
        self.assertEqual(kinds, {'slow', 'repeated'})

    def test_typing_in_one_field_is_one_entry(self):
        for sec in (0, 1, 2):
            self.add('ui', sec, action='change', target='Name', page='/')
        self.assertEqual(len(qm_analysis.build(self.s, list(self.s.events.all()))['actions']), 1)


class QmViewTests(QualityBase):
    def post(self, name, data, **kw):
        return self.client.post(reverse(name, **kw), json.dumps(data), content_type='application/json')

    def test_page_data_and_login(self):
        self.assertEqual(self.client.get(reverse('db_manager')).status_code, 200)
        with mock.patch.object(qm_session, 'playwright_available', return_value=False):
            data = self.client.get(reverse('db_manager_data'), {'project': self.project.pk}).json()
        self.assertFalse(data['playwright'])
        self.assertFalse(data['connections'][0]['supported'])            # SQLite has no query statistics
        self.client.logout()
        self.assertEqual(self.client.get(reverse('db_manager')).status_code, 302)

    def oracle(self):
        return DbConnection.objects.create(project=self.project, name='ora', db_type='oracle', host='h', port=1521, database='S')

    def test_start_validation(self):
        ora = self.oracle()
        base = {'project': self.project.pk, 'connection': ora.pk, 'url': 'https://app.example'}
        self.assertEqual(self.post('db_manager_start', dict(base, url='ftp://x')).status_code, 400)
        self.assertEqual(self.post('db_manager_start', dict(base, connection=self.conn.pk)).status_code, 400)  # sqlite
        self.assertEqual(self.post('db_manager_start', dict(base, connection=0)).status_code, 400)
        with mock.patch.object(qm_session, 'playwright_available', return_value=False):
            r = self.post('db_manager_start', base)
        self.assertEqual(r.status_code, 400)
        self.assertIn('pip install playwright', r.json()['error'])
        self.assertEqual(QmSession.objects.get().status, 'error')

    def test_start_runs_a_session(self):
        ora = self.oracle()
        with mock.patch.object(qm_session, 'start_session') as start:
            r = self.post('db_manager_start', {'project': self.project.pk, 'connection': ora.pk, 'url': 'https://app.example',
                                               'slow_ms': '250', 'name': 'Flow'}).json()
        self.assertTrue(r['ok'])
        start.assert_called_once()
        s = QmSession.objects.get()
        self.assertEqual((s.slow_ms, s.name, s.connection), (250, 'Flow', ora))
        self.assertEqual(r['session']['database'], 'ora')
        self.assertFalse(hasattr(s, 'password'))                          # no application credentials are kept

    def test_start_with_all_databases(self):
        self.oracle()
        with mock.patch.object(qm_session, 'start_session') as start:
            r = self.post('db_manager_start', {'project': self.project.pk, 'connection': 'all', 'url': 'https://app.example/login'}).json()
        self.assertTrue(r['ok'])
        self.assertEqual(r['session']['database'], 'All databases')
        self.assertIsNone(QmSession.objects.get().connection)
        start.assert_called_once()

    def test_all_databases_needs_a_connection(self):
        DbConnection.objects.all().delete()
        r = self.post('db_manager_start', {'project': self.project.pk, 'connection': 'all', 'url': 'https://app.example'})
        self.assertEqual(r.status_code, 400)

    def test_timeline_stop_and_delete(self):
        s = QmSession.objects.create(project=self.project, connection=self.conn, app_url='https://a.example', status='stopped')
        QmEvent.objects.create(session=s, kind='ui', at=timezone.now(), data={'action': 'click', 'target': 'Go', 'page': '/'})
        QmEvent.objects.create(session=s, kind='sql', at=timezone.now(), data={
            'sql': 'select ? from t', 'op': 'SELECT', 'tables': ['T'], 'executions': 1, 'ms': 3.0, 'rows': 1,
            'source': 'x', 'precision': 'delta', 'schema': ''})
        data = self.client.get(reverse('db_manager_timeline', args=[s.pk])).json()
        self.assertEqual(data['timeline']['actions'][0]['summary']['queries'], 1)
        self.assertTrue(self.post('db_manager_stop', {}, kwargs={'session_id': s.pk}).json()['ok'])
        self.post('db_manager_delete', {}, kwargs={'session_id': s.pk})
        self.assertEqual(QmSession.objects.count(), 0)
        self.assertEqual(QmEvent.objects.count(), 0)


# ---------------------------------------------------------------- Phase 1: policy gate and audit log
from . import policy  # noqa: E402
from .models import AuditLog  # noqa: E402
from .executor import NeedsConfirmation  # noqa: E402
from apitesting.models import Environment  # noqa: E402


class PolicyAuditTests(StudioFlowTests):
    """Same temporary SQLite database as the Studio tests."""

    def run_as_tester(self, sql, **kw):
        return run_select(self.conn, sql, user=self.user, **kw)

    # -- risk classification
    def test_risk_of(self):
        self.assertIn('without WHERE', policy.risk_of('delete from orders'))
        self.assertIn('without WHERE', policy.risk_of('UPDATE orders SET status = 1'))
        self.assertEqual(policy.risk_of("delete from orders where id = 'a1'"), '')
        self.assertEqual(policy.risk_of("update orders set status = 'X' where id = 'a1'"), '')
        self.assertIn('DROP', policy.risk_of('drop table orders'))
        self.assertIn('TRUNCATE', policy.risk_of('truncate table orders'))
        self.assertIn('ALTER', policy.risk_of('alter table orders add x int'))
        self.assertEqual(policy.risk_of("insert into orders values ('a3', 'NEW', 1)"), '')
        self.assertEqual(policy.risk_of('select * from orders'), '')
        self.assertEqual(policy.risk_of(''), '')
        self.assertEqual(policy.risk_of('BEGIN pkg.run; END;'), '')            # PL/SQL blocks are not parsed as one statement

    # -- confirmation of risky statements
    def test_risky_statement_needs_confirmation_and_changes_nothing_until_confirmed(self):
        with self.assertRaises(NeedsConfirmation):
            self.run_as_tester('delete from orders')
        self.assertEqual(self.count_orders(), 2)
        self.run_as_tester('delete from orders', confirm=True)
        self.assertEqual(self.count_orders(), 0)

    def test_normal_write_runs_without_confirmation(self):
        self.run_as_tester("insert into orders values ('a3', 'NEW', 5)")
        self.assertEqual(self.count_orders(), 3)

    def test_studio_view_asks_then_runs_with_confirm(self):
        url = reverse('db_studio_run')
        body = {'project': self.project.pk, 'connection': self.conn.pk, 'sql': 'delete from orders'}
        first = self.client.post(url, json.dumps(body), content_type='application/json').json()
        self.assertFalse(first['ok'])
        self.assertTrue(first['needs_confirm'])
        self.assertEqual(self.count_orders(), 2)
        second = self.client.post(url, json.dumps(dict(body, confirm=True)), content_type='application/json').json()
        self.assertTrue(second['result']['changed'])
        self.assertEqual(self.count_orders(), 0)

    # -- production
    def make_production(self):
        env = Environment.objects.create(project=self.project, name='Production')
        self.conn.environment = env
        self.conn.save()

    def test_production_connection_is_read_only_by_default(self):
        self.make_production()
        self.assertEqual(self.run_as_tester('select count(*) from orders')['rows'], [[2]])
        with self.assertRaises(NotReadOnly) as ctx:
            self.run_as_tester("insert into orders values ('a3', 'NEW', 5)")
        self.assertIn('production', str(ctx.exception))
        self.assertEqual(self.count_orders(), 2)

    def test_production_can_be_opened_for_writes_explicitly(self):
        self.make_production()
        self.conn.options = {'opt_prod_write': True}
        self.conn.save()
        self.run_as_tester("insert into orders values ('a3', 'NEW', 5)")
        self.assertEqual(self.count_orders(), 3)

    def test_qa_environment_is_not_production(self):
        self.conn.environment = Environment.objects.create(project=self.project, name='QA')
        self.conn.save()
        self.run_as_tester("insert into orders values ('a3', 'NEW', 5)")
        self.assertEqual(self.count_orders(), 3)

    def test_data_quality_source_only_reads_even_on_a_write_connection(self):
        with self.assertRaises(NotReadOnly):
            run_select(self.conn, 'delete from orders', source='dq')
        self.assertEqual(self.count_orders(), 2)

    # -- audit
    def test_every_outcome_is_audited_without_literal_values(self):
        self.run_as_tester("select * from orders where id = 'a1'")
        with self.assertRaises(QueryError):
            self.run_as_tester('select * from missing_table')
        self.conn.options = {'opt_access': 'read_only'}
        self.conn.save()
        with self.assertRaises(NotReadOnly):
            self.run_as_tester("delete from orders where id = 'a1'")
        rows = list(AuditLog.objects.order_by('id'))
        self.assertEqual([r.outcome for r in rows], ['ok', 'error', 'blocked'])
        ok = rows[0]
        self.assertEqual((ok.username, ok.connection_name, ok.operation, ok.source, ok.rows), ('tester', 'local', 'SELECT', 'studio', 1))
        self.assertNotIn('a1', ok.sql_text)                                    # literals are hidden
        self.assertIn('?', ok.sql_text)
        self.assertTrue(rows[2].reason)
        self.assertEqual(rows[2].operation, 'DELETE')

    def test_confirmation_request_is_audited_as_blocked(self):
        with self.assertRaises(NeedsConfirmation):
            self.run_as_tester('delete from orders')
        self.assertEqual(AuditLog.objects.get().outcome, 'blocked')

    def test_audit_failure_never_breaks_the_query(self):
        with mock.patch.object(AuditLog.objects, 'create', side_effect=RuntimeError('db down')):
            res = self.run_as_tester('select count(*) from orders')
        self.assertEqual(res['rows'], [[2]])

    def test_audit_survives_connection_deletion(self):
        self.run_as_tester('select 1')
        self.conn.delete()
        row = AuditLog.objects.get()
        self.assertIsNone(row.connection)
        self.assertEqual(row.connection_name, 'local')

    def test_data_quality_run_is_audited_with_its_source(self):
        res = run_select(self.conn, 'select count(*) from orders', source='dq')
        self.assertEqual(res['rows'], [[2]])
        self.assertEqual(AuditLog.objects.get().source, 'dq')


# ---------------------------------------------------------------- Phase 1: export, explain, audit screen
from . import explain as explain_mod, export as export_mod  # noqa: E402


class ExportTests(TestCase):
    def test_csv_has_bom_header_and_neutralises_formulas(self):
        body = export_mod.to_csv(['id', 'note'], [['a1', '=cmd()'], [2, None], ['-5', 'ok']])
        self.assertTrue(body.startswith(b'\xef\xbb\xbf'))                       # Excel reads it as UTF-8
        text = body.decode('utf-8-sig').splitlines()
        self.assertEqual(text[0], 'id,note')
        self.assertEqual(text[1], "a1,'=cmd()")                                # a formula-looking cell is not run
        self.assertEqual(text[2], '2,')
        self.assertEqual(text[3], '-5,ok')                                      # a plain negative number stays a number

    def test_json_is_a_list_of_objects_and_keeps_unicode(self):
        data = json.loads(export_mod.to_json(['id', 'name'], [[1, 'عمر'], [2, None]]))
        self.assertEqual(data, [{'id': 1, 'name': 'عمر'}, {'id': 2, 'name': None}])

    def test_render_and_file_name(self):
        self.assertEqual(export_mod.render('csv', ['a'], [[1]])[2], 'csv')
        with self.assertRaises(ValueError):
            export_mod.render('xlsx', ['a'], [[1]])
        self.assertEqual(export_mod.file_name('My step / 1', 'csv'), 'My_step_1.csv')
        self.assertEqual(export_mod.file_name('', 'json'), 'query.json')


class ExportExplainViewTests(StudioFlowTests):
    def post(self, name, data):
        return self.client.post(reverse(name), json.dumps(data), content_type='application/json')

    def body(self, **kw):
        return dict({'project': self.project.pk, 'connection': self.conn.pk, 'sql': 'select id, status from orders order by id',
                     'name': 'Orders'}, **kw)

    def test_export_csv_download(self):
        r = self.post('db_studio_export', self.body(format='csv'))
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachment; filename="Orders.csv"', r['Content-Disposition'])
        self.assertEqual(r['X-Export-Rows'], '2')
        self.assertEqual(r.content.decode('utf-8-sig').splitlines(), ['id,status', 'a1,NEW', 'a2,DONE'])

    def test_export_json_download(self):
        r = self.post('db_studio_export', self.body(format='json'))
        self.assertEqual(json.loads(r.content), [{'id': 'a1', 'status': 'NEW'}, {'id': 'a2', 'status': 'DONE'}])

    def test_export_refuses_writes_and_unknown_formats(self):
        r = self.post('db_studio_export', self.body(sql='delete from orders', format='csv'))
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.count_orders(), 2)                                # nothing was deleted
        self.assertEqual(self.post('db_studio_export', self.body(format='xlsx')).status_code, 400)

    def test_export_uses_the_variables_and_is_audited(self):
        r = self.post('db_studio_export', self.body(sql="select id from orders where id = '{{who}}'", format='csv',
                                                     test_values={'who': 'a2'}))
        self.assertEqual(r.content.decode('utf-8-sig').splitlines(), ['id', 'a2'])
        row = AuditLog.objects.get(source='export')
        self.assertEqual((row.outcome, row.username), ('ok', 'tester'))

    def test_export_is_not_limited_to_the_grid_size(self):
        db = sqlite3.connect(self.path)
        db.executemany('insert into orders values (?, ?, ?)', [(f'x{i}', 'N', i) for i in range(700)])
        db.commit()
        db.close()
        r = self.post('db_studio_export', self.body(sql='select id from orders', format='csv'))
        self.assertEqual(r['X-Export-Rows'], '702')                             # the grid shows 500; the file has everything

    def test_explain_returns_a_plan_without_running_the_query(self):
        r = self.post('db_studio_explain', self.body(sql='select * from orders where id = 1')).json()
        self.assertTrue(r['ok'])
        self.assertIn('SCAN', r['plan']['text'].upper())
        self.assertEqual(AuditLog.objects.get(source='explain').operation, 'SELECT')

    def test_explain_only_takes_a_select(self):
        r = self.post('db_studio_explain', self.body(sql='delete from orders')).json()
        self.assertFalse(r['ok'])
        self.assertEqual(self.count_orders(), 2)

    def test_explain_on_an_unsupported_database_says_so(self):
        self.conn.db_type = 'sqlserver'
        with self.assertRaises(QueryError):
            explain_mod.explain(self.conn, 'select 1', user=self.user)


class AuditViewTests(StudioFlowTests):
    def test_requires_login_and_lists_rows(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('db_audit')).status_code, 302)
        self.client.force_login(self.user)
        run_select(self.conn, 'select 1 from orders', user=self.user)
        with self.assertRaises(NotReadOnly):
            run_select(self.conn, 'drop table orders', source='dq')
        page = self.client.get(reverse('db_audit') + f'?project={self.project.pk}')
        self.assertContains(page, 'select ? from orders')
        self.assertContains(page, 'blocked')
        only_blocked = self.client.get(reverse('db_audit') + f'?project={self.project.pk}&outcome=blocked')
        self.assertNotContains(only_blocked, 'select ? from orders')
        self.assertContains(only_blocked, 'drop table orders')

    def test_audit_only_shows_its_own_project(self):
        other = Project.objects.create(name='Other', key='OTH')
        other_conn = DbConnection.objects.create(project=other, name='o', db_type='sqlite', database=self.path)
        run_select(other_conn, 'select 2 from orders', user=self.user)
        page = self.client.get(reverse('db_audit') + f'?project={self.project.pk}')
        self.assertNotContains(page, 'select ? from orders')
