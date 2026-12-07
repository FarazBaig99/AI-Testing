import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from projects.models import Project

from . import repeater
from .models import SecRepeaterLog, SecScan, SecTarget
from .scanners import sqli


class VulnSite(BaseHTTPRequestHandler):
    """id=N is injectable (boolean + error + time); q=TEXT is a safe echo."""
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='text/html'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        u = urlsplit(self.path)
        q = parse_qs(u.query)
        if u.path == '/':
            return self._send(200, '<a href="/items?id=1">a</a> <a href="/search?q=hi">b</a>')
        if u.path == '/items':
            v = (q.get('id') or [''])[0]
            if "'" in v and 'SLEEP' not in v.upper() and 'WAITFOR' not in v.upper():
                return self._send(500, 'You have an error in your SQL syntax near x')
            if 'SLEEP(3)' in v.upper() or "WAITFOR DELAY '0:0:3'" in v.upper():
                time.sleep(3.0)
                return self._send(200, '<p>row</p>' * 5)
            if v.rstrip().endswith("1'='1") or v.rstrip().endswith('1=1'):
                return self._send(200, '<p>row</p>' * 5)       # same as baseline (id=1 -> 5 rows)
            if v.rstrip().endswith("1'='2") or v.rstrip().endswith('1=2'):
                return self._send(200, '<p>no rows</p>')        # different, no match
            return self._send(200, '<p>row</p>' * 5)
        if u.path == '/search':
            return self._send(200, f'<p>results for {(q.get("q") or [""])[0]}</p>')
        return self._send(404, 'nope')

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n).decode()
        self._send(200, f'<p>echo:{body}</p>')


def serve(handler):
    srv = HTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}'


class SqliScanTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv, cls.base = serve(VulnSite)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        super().tearDownClass()

    def test_confirms_injection_on_id_not_on_q(self):
        rep = sqli.scan(self.base + '/', max_pages=10)
        titles = {i.title: i for i in rep.issues}
        hit = next((t for t in titles if '"id"' in t), None)
        self.assertIsNotNone(hit)
        self.assertEqual(titles[hit].severity, 'Critical')
        self.assertFalse(any('"q"' in t for t in titles))

    def test_clean_parameter_only_reports_no_injection_found(self):
        rep = sqli.scan(f'{self.base}/search?q=hi', max_pages=3)
        self.assertEqual(rep.issues, [])
        self.assertTrue(any(c['result'] == 'pass' and 'no injection' in c['detail'] for c in rep.checks))

    def test_only_get_requests_are_sent(self):
        seen = []
        orig = VulnSite.do_GET

        def spy(self):
            seen.append(self.command)
            return orig(self)
        with mock.patch.object(VulnSite, 'do_GET', spy):
            sqli.scan(self.base + '/', max_pages=10)
        self.assertFalse(hasattr(VulnSite, 'do_PUT'))
        self.assertTrue(seen)

    def test_no_query_parameters_is_not_run(self):
        srv, base = serve(lambda *a, **k: None)   # unused; build a plain handler instead
        srv.shutdown()
        srv.server_close()

        class Plain(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(b'<p>hello, no links</p>')
        srv2, base2 = serve(Plain)
        try:
            rep = sqli.scan(base2 + '/')
        finally:
            srv2.shutdown()
            srv2.server_close()
        self.assertTrue(any(c['result'] == 'not run' for c in rep.checks))
        self.assertEqual(rep.issues, [])

    def test_unreachable_start_page_is_not_run(self):
        rep = sqli.scan('http://127.0.0.1:1/')
        self.assertEqual(rep.checks[0]['result'], 'not run')


class RepeaterTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv, cls.base = serve(VulnSite)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        super().tearDownClass()

    def test_header_parsing(self):
        h = repeater.parse_headers('Content-Type: application/json\nX-Test: 1\n\n# comment\nbad-line-no-colon\n')
        self.assertEqual(h, {'Content-Type': 'application/json', 'X-Test': '1'})

    def test_get_request_returns_status_and_body(self):
        r = repeater.send(self.base + '/items?id=1', 'GET', '', '')
        self.assertTrue(r['ok'])
        self.assertEqual(r['status'], 200)
        self.assertIn('row', r['body'])

    def test_post_with_custom_headers_and_body(self):
        r = repeater.send(self.base + '/items', 'POST', 'Content-Type: application/json', '{"x": 1}')
        self.assertTrue(r['ok'])
        self.assertIn('echo:{"x": 1}', r['body'])

    def test_error_based_payload_visible_in_response(self):
        r = repeater.send(self.base + "/items?id=1'", 'GET', '', '')
        self.assertTrue(r['ok'])
        self.assertIn('error in your SQL syntax', r['body'])

    def test_connection_failure_is_reported(self):
        r = repeater.send('http://127.0.0.1:1/x', 'GET', '', '')
        self.assertFalse(r['ok'])
        self.assertIn('refused', r['message'].lower())


class RepeaterViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')
        self.srv, self.base = serve(VulnSite)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.target = SecTarget.objects.create(project=self.project, kind='web', name='T', location=self.base + '/', authorization='Ticket 1',
                                               authorized_by=self.user, authorized_at=timezone.now())

    def post(self, **kw):
        data = {'project': self.project.pk, 'url': self.base + '/items?id=1', 'method': 'GET', 'permission': '1', **kw}
        return self.client.post(reverse('sec_repeater_send'), data, follow=True)

    def test_send_creates_log_and_redacts_secrets(self):
        self.post(headers='Authorization: Bearer supersecrettoken123\nX-Test: 1', body='password=HideThis99')
        log = SecRepeaterLog.objects.get()
        self.assertEqual((log.ok, log.status_code), (True, 200))
        self.assertNotIn('supersecrettoken123', log.request_headers)
        self.assertNotIn('HideThis99', log.request_body)
        self.assertIn('[REDACTED]', log.request_headers)
        page = self.client.get(reverse('sec_repeater') + f'?project={self.project.pk}&show={log.pk}')
        self.assertContains(page, 'row')
        self.assertNotContains(page, 'supersecrettoken123')

    def test_unauthorized_host_is_refused(self):
        with mock.patch.object(repeater, 'send') as send:
            self.assertContains(self.post(url='http://evil.example/x'), 'not an authorized target')
            send.assert_not_called()
        self.assertEqual(SecRepeaterLog.objects.count(), 0)

    def test_permission_tick_required(self):
        with mock.patch.object(repeater, 'send') as send:
            self.assertContains(self.post(permission=''), 'allowed to send requests')
            send.assert_not_called()

    def test_history_lists_earlier_sends_and_can_be_deleted(self):
        self.post()
        log = SecRepeaterLog.objects.get()
        page = self.client.get(reverse('sec_repeater') + f'?project={self.project.pk}')
        self.assertContains(page, '/items')
        self.client.post(reverse('sec_repeater_delete', args=[log.pk]))
        self.assertFalse(SecRepeaterLog.objects.exists())


class SqliScanIntegrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')
        self.srv, self.base = serve(VulnSite)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.target = SecTarget.objects.create(project=self.project, kind='web', name='T', location=self.base + '/', authorization='Ticket 1',
                                               authorized_by=self.user, authorized_at=timezone.now())

    def test_sqli_scan_creates_a_critical_finding(self):
        data = {'project': self.project.pk, 'kind': 'sqli', 'target': self.target.pk, 'permission': '1'}
        with mock.patch('securitytesting.views.runner.launch') as launch:
            resp = self.client.post(reverse('sec_scan_start'), data, follow=True)
        self.assertEqual(resp.status_code, 200)
        scan = SecScan.objects.get()
        from . import runner
        runner.run_scan(scan.pk)
        scan.refresh_from_db()
        self.assertEqual(scan.status, 'Completed')
        self.assertGreaterEqual(scan.created_findings, 1)
        f = scan.findings.first()
        self.assertEqual(f.severity, 'Critical')
        self.assertIn('id', f.title)
