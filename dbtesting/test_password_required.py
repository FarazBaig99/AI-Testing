"""The fix for the misleading ORA-01017: a connection whose password is not saved must say so clearly and let the
user give the password just for this run (kept in memory only), instead of a confusing credential error."""
import json
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from projects.models import Project

from . import executor
from .executor import PasswordRequired, QueryError, needs_password, open_conn
from .models import DbConnection


class NeedsPasswordTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='P')
        self.conn = DbConnection.objects.create(
            project=self.project, name='(QA)ACS_METADATA.PSW.GOV.PK', db_type='oracle',
            host='ACS-QA-RAC-DB-SCAN.psw.gov.pk', port=1541, database='ACS_METADATA.PSW.GOV.PK',
            username='FARAZ_BAIG', password='', options={'opt_save_password': False})
        self.addCleanup(lambda: executor.clear_runtime_password(self.conn.pk))

    def test_password_not_saved_needs_one(self):
        self.assertTrue(needs_password(self.conn))

    def test_a_saved_password_does_not_need_one(self):
        self.conn.password = 'x'
        self.assertFalse(needs_password(self.conn))

    def test_runtime_password_also_satisfies_it(self):
        executor.set_runtime_password(self.conn.pk, 'typed-in-for-this-run')
        self.assertFalse(needs_password(self.conn))
        self.assertEqual(executor.effective_password(self.conn), 'typed-in-for-this-run')

    def test_clearing_the_runtime_password_needs_one_again(self):
        executor.set_runtime_password(self.conn.pk, 'x')
        executor.clear_runtime_password(self.conn.pk)
        self.assertTrue(needs_password(self.conn))

    def test_sqlite_never_needs_a_password(self):
        self.conn.db_type, self.conn.database = 'sqlite', '/tmp/x.db'
        self.assertFalse(needs_password(self.conn))

    def test_no_username_does_not_need_a_password(self):
        self.conn.username = ''
        self.assertFalse(needs_password(self.conn))

    def test_open_conn_raises_password_required_before_touching_the_network(self):
        with mock.patch('dbtesting.connect._open') as real_open:
            with self.assertRaises(PasswordRequired) as ctx:
                open_conn(self.conn)
            real_open.assert_not_called()                          # no login attempt was made (would risk account lockout)
        self.assertIn('not saved', str(ctx.exception))
        self.assertIn(self.conn.name, str(ctx.exception))

    def test_runtime_password_is_the_one_actually_sent_to_the_driver(self):
        executor.set_runtime_password(self.conn.pk, 'typed-in-for-this-run')
        with mock.patch('dbtesting.connect._open') as real_open:
            real_open.return_value = mock.Mock()
            open_conn(self.conn)
        self.assertEqual(real_open.call_args[0][5], 'typed-in-for-this-run')

    def test_a_wrong_saved_password_is_a_plain_database_error_not_password_required(self):
        self.conn.password = 'wrong'
        with mock.patch('dbtesting.connect._open', side_effect=RuntimeError('ORA-01017: invalid credential')):
            with self.assertRaises(QueryError) as ctx:
                executor.run_sql(self.conn, 'select 1 from dual')
        self.assertNotIsInstance(ctx.exception, PasswordRequired)
        self.assertIn('ORA-01017', str(ctx.exception))


class PasswordRequiredViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')
        self.conn = DbConnection.objects.create(
            project=self.project, name='ACS_METADATA', db_type='oracle', host='db.example', port=1541,
            database='ACS_METADATA', username='FARAZ_BAIG', password='', options={'opt_save_password': False})
        self.addCleanup(lambda: executor.clear_runtime_password(self.conn.pk))

    def post(self, name, data, **kw):
        return self.client.post(reverse(name, **kw), json.dumps(data), content_type='application/json')

    def test_studio_run_reports_need_password_not_a_raw_database_error(self):
        r = self.post('db_studio_run', {'project': self.project.pk, 'connection': self.conn.pk, 'sql': 'select 1 from dual'}).json()
        self.assertFalse(r['ok'])
        self.assertTrue(r['need_password'])
        self.assertEqual(r['connection_id'], self.conn.pk)
        self.assertNotIn('ORA-01017', r['error'])

    def test_studio_explain_reports_need_password(self):
        r = self.post('db_studio_explain', {'project': self.project.pk, 'connection': self.conn.pk, 'sql': 'select 1 from dual'}).json()
        self.assertFalse(r['ok'])
        self.assertTrue(r['need_password'])
        self.assertEqual(r['connection_id'], self.conn.pk)

    def test_schema_and_explorer_endpoints_report_need_password(self):
        for name, args, qs in [('db_schema', [self.conn.pk], {}), ('db_explorer_list', [self.conn.pk, 'tables'], {}),
                               ('db_explorer_definition', [self.conn.pk], {'category': 'tables', 'schema': 'S', 'name': 'T'})]:
            r = self.client.get(reverse(name, args=args), qs).json()
            self.assertFalse(r['ok'], name)
            self.assertTrue(r['need_password'], name)
            self.assertEqual(r['connection'], self.conn.pk, name)
            self.assertEqual(r['connection_name'], self.conn.name, name)

    def test_setting_the_password_lets_the_run_proceed_past_the_password_check(self):
        res = self.post('db_connection_password', {'connection': self.conn.pk, 'password': 'sess-only-pw'})
        self.assertTrue(res.json()['ok'])
        with mock.patch('dbtesting.connect._open', side_effect=RuntimeError('network unreachable')):
            r = self.post('db_studio_run', {'project': self.project.pk, 'connection': self.conn.pk, 'sql': 'select 1 from dual'}).json()
        self.assertFalse(r.get('need_password'))                   # past the password gate now; a different error follows
        self.assertIn('network unreachable', r['error'])

    def test_set_password_requires_a_value(self):
        r = self.post('db_connection_password', {'connection': self.conn.pk, 'password': ''}).json()
        self.assertFalse(r['ok'])

    def test_clear_password_removes_it(self):
        self.post('db_connection_password', {'connection': self.conn.pk, 'password': 'x'})
        self.post('db_connection_password', {'connection': self.conn.pk, 'clear': True})
        r = self.post('db_studio_run', {'project': self.project.pk, 'connection': self.conn.pk, 'sql': 'select 1 from dual'}).json()
        self.assertTrue(r['need_password'])

    def test_password_set_for_one_connection_does_not_leak_to_another(self):
        other = DbConnection.objects.create(project=self.project, name='Other', db_type='oracle', host='db2.example',
                                            port=1541, database='OTHER', username='someone', password='',
                                            options={'opt_save_password': False})
        self.addCleanup(lambda: executor.clear_runtime_password(other.pk))
        self.post('db_connection_password', {'connection': self.conn.pk, 'password': 'only-for-first'})
        r = self.post('db_studio_run', {'project': self.project.pk, 'connection': other.pk, 'sql': 'select 1 from dual'}).json()
        self.assertTrue(r['need_password'])

    def test_requires_login(self):
        self.client.logout()
        res = self.post('db_connection_password', {'connection': self.conn.pk, 'password': 'x'})
        self.assertNotEqual(res.status_code, 200)
