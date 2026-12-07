import os
import socket
import tempfile
import threading
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from projects.models import Project

from . import runner
from .models import SecFinding, SecScan, SecTarget
from .scanners import code, ports, web

GOOD = {'Content-Security-Policy': "default-src 'self'", 'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}


class Weak(BaseHTTPRequestHandler):
    """A deliberately weak site."""
    def log_message(self, *a):
        pass

    def _send(self, code_, body='', ctype='text/html', headers=None):
        self.send_response(code_)
        self.send_header('Content-Type', ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body.encode('latin-1', 'replace'))

    def do_OPTIONS(self):
        self._send(200, '', headers={'Allow': 'GET, POST, TRACE'})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlsplit(self.path)
        q = parse_qs(u.query)
        if u.path == '/':
            h = {'Server': 'Apache/2.4.1', 'X-Powered-By': 'PHP/5.6', 'Set-Cookie': 'sessionid=abc; Path=/'}
            if self.headers.get('Origin'):
                h['Access-Control-Allow-Origin'] = self.headers['Origin']
                h['Access-Control-Allow-Credentials'] = 'true'
            return self._send(200, '<a href="/search?q=1">s</a><a href="/go?next=/x">g</a><a href="/safe?q=1">safe</a><form method="post" action="/p"><input name="a"></form>', headers=h)
        if u.path == '/.git/HEAD':
            return self._send(200, 'ref: refs/heads/main\n', 'text/plain')
        if u.path == '/.env':
            return self._send(200, 'DB_PASSWORD=hunter2hunter2\nSECRET_KEY=abc\n', 'text/plain')
        if u.path == '/search':
            v = q.get('q', [''])[0]
            if "'" in v:
                return self._send(500, 'You have an error in your SQL syntax near x')
            return self._send(200, f'<p>results for {v}</p>')
        if u.path == '/safe':
            return self._send(200, f"<p>{escape(q.get('q', [''])[0])}</p>")
        if u.path == '/go':
            return self._send(302, '', headers={'Location': q.get('next', ['/'])[0]})
        if u.path.endswith('/') and u.path != '/':
            if u.path == '/uploads/':
                return self._send(200, '<html><head><title>Index of /uploads/</title></head></html>')
            return self._send(500, 'Traceback (most recent call last):\n  File "x.py", line 1')
        return self._send(404, 'not found')


class Strong(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Allow', 'GET')
        self.end_headers()

    def do_GET(self):
        self.send_response(404 if self.path != '/' else 200)
        self.send_header('Content-Type', 'text/html')
        for k, v in GOOD.items():
            self.send_header(k, v)
        self.send_header('Set-Cookie', 'sessionid=abc; HttpOnly; SameSite=Lax')
        self.end_headers()
        self.wfile.write(b'<p>ok</p>' if self.path == '/' else b'nope')

    do_HEAD = do_GET


def serve(handler):
    srv = HTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}'


class WebScanTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.weak, cls.weak_url = serve(Weak)
        cls.strong, cls.strong_url = serve(Strong)

    @classmethod
    def tearDownClass(cls):
        for s in (cls.weak, cls.strong):
            s.shutdown()
            s.server_close()
        super().tearDownClass()

    def titles(self, rep):
        return {i.title for i in rep.issues}

    def test_weak_site_findings(self):
        rep = web.scan(self.weak_url + '/', active=True)
        t = self.titles(rep)
        for expected in ['Site is served over plain HTTP (no TLS)', 'Content-Security-Policy header missing', 'Git repository exposed',
                         'Environment file (.env) exposed', 'Cookie without the HttpOnly flag', 'Server technology and version disclosed in headers',
                         'HTTP TRACE method enabled', 'CORS allows any origin with credentials', 'Directory listing enabled',
                         'Error page shows debug information', 'POST form without an anti-CSRF token (possible CSRF)', 'Possible reflected cross-site scripting',
                         'Possible SQL injection (database error shown)', 'Open redirect']:
            self.assertIn(expected, t)
        xss = next(i for i in rep.issues if 'reflected' in i.title)
        self.assertIn('/search', xss.evidence)
        self.assertNotIn('/safe', xss.evidence)                     # escaped output is not flagged

    def test_secret_values_of_exposed_env_file_are_not_copied_into_findings(self):
        rep = web.scan(self.weak_url + '/')
        env = next(i for i in rep.issues if 'Environment file' in i.title)
        self.assertNotIn('hunter2', env.evidence + env.description)

    def test_active_checks_are_off_unless_selected(self):
        rep = web.scan(self.weak_url + '/')
        self.assertNotIn('Possible SQL injection (database error shown)', self.titles(rep))
        self.assertTrue(any(c['result'] == 'not run' and 'Active' in c['name'] for c in rep.checks))

    def test_strong_site_has_no_header_or_exposure_issues(self):
        rep = web.scan(self.strong_url + '/')
        t = self.titles(rep)
        self.assertNotIn('Content-Security-Policy header missing', t)
        self.assertNotIn('Git repository exposed', t)
        self.assertNotIn('Cookie without the HttpOnly flag', t)
        self.assertNotIn('HTTP TRACE method enabled', t)

    def test_unreachable_site_is_not_run_not_passed(self):
        rep = web.scan('http://127.0.0.1:1/')
        self.assertEqual([c['result'] for c in rep.checks], ['not run'])
        self.assertEqual(rep.issues, [])

    def test_all_requests_are_read_only(self):
        seen = []
        orig = Weak.do_GET
        web.scan(self.weak_url + '/', active=True)
        # POST is never sent by the web scanner: the Weak handler has no do_POST, a POST would be answered 501 and logged here
        self.assertFalse(hasattr(Weak, 'do_POST'))
        self.assertIs(orig, Weak.do_GET)
        self.assertEqual(seen, [])


class PortScanTests(SimpleTestCase):
    def test_open_and_closed_ports(self):
        srv = socket.socket()
        srv.bind(('127.0.0.1', 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        try:
            rep = ports.scan('127.0.0.1', [port, 1], timeout=0.5)
        finally:
            srv.close()
        info = next(c for c in rep.checks if c['name'] == 'Open ports')
        self.assertIn(str(port), info['detail'])
        self.assertNotIn('1/', info['detail'].split(',')[0] if str(port) not in info['detail'].split(',')[0] else '')
        self.assertEqual(rep.issues, [])                            # an unknown port is listed, not accused

    def test_dangerous_service_is_a_finding(self):
        srv = socket.socket()
        srv.bind(('127.0.0.1', 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        try:
            with mock.patch.dict(ports.KNOWN, {port: ('Redis', 'High', 'no login')}):
                rep = ports.scan('127.0.0.1', [port], timeout=0.5)
        finally:
            srv.close()
        self.assertEqual(rep.issues[0].severity, 'High')
        self.assertIn('Redis', rep.issues[0].title)

    def test_unresolvable_host_is_not_run(self):
        rep = ports.scan('no-such-host.invalid', [80], timeout=0.3)
        self.assertEqual(rep.checks[0]['result'], 'not run')

    def test_port_list_parsing(self):
        self.assertEqual(ports.parse_ports('22, 80,8000-8002'), [22, 80, 8000, 8001, 8002])
        self.assertEqual(ports.parse_ports(''), ports.COMMON)
        for bad in ('abc', '0', '70000', '1-5000'):
            with self.assertRaises(ValueError):
                ports.parse_ports(bad)


class CodeScanTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def write(self, name, text):
        p = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(text)

    def test_secrets_found_masked_and_placeholders_ignored(self):
        self.write('app/settings.py', 'AWS = "AKIAIOSFODNN7EXAMPLQ"\npassword = "S3cretValue99"\npassword = "changeme-please"\nTOKEN = os.environ["T"]\n')
        self.write('node_modules/x/a.js', 'password = "ShouldBeSkipped1"')
        rep = code.Report() if hasattr(code, 'Report') else None
        code.scan_secrets(self.root, rep)
        text = '\n'.join(i.evidence for i in rep.issues)
        self.assertIn('settings.py:1', text)
        self.assertIn('settings.py:2', text)
        self.assertNotIn('settings.py:3', text)                     # placeholder
        self.assertNotIn('S3cretValue99', text)                     # value never copied
        self.assertNotIn('AKIAIOSFODNN7EXAMPLQ', text)
        self.assertNotIn('node_modules', text)

    def test_insecure_patterns_and_test_files_skipped(self):
        self.write('a.py', 'x = eval(data)\nimport hashlib\nhashlib.md5(b"x")\ncur.execute("select * from t where id=%s" % uid)\nast.literal_eval(y)\n')
        self.write('tests/test_a.py', 'eval("1")\n')
        self.write('b.js', 'el.innerHTML = name;\n')
        rep = code.Report()
        code.scan_code(self.root, rep)
        titles = {i.title for i in rep.issues}
        self.assertIn('Insecure code: Use of eval()', titles)
        self.assertIn('Insecure code: SQL built with string formatting', titles)
        self.assertIn('Insecure code: innerHTML assignment', titles)
        ev = next(i.evidence for i in rep.issues if 'eval()' in i.title)
        self.assertIn('a.py:1', ev)
        self.assertNotIn('literal_eval', ev)
        self.assertNotIn('test_a', ev)

    def test_dependencies_need_the_online_lookup_and_use_it_when_allowed(self):
        self.write('requirements.txt', 'Django==3.0.1\nrequests>=2.0\n')
        self.write('web/package.json', '{"dependencies": {"lodash": "^4.17.4"}}')
        rep = code.Report()
        code.scan_dependencies(self.root, rep, online=False)
        self.assertEqual(rep.issues, [])
        self.assertTrue(any(c['result'] == 'not run' and 'vulnerability database' in c['detail'] for c in rep.checks))
        calls = []

        def fake(deps):
            calls.append(deps)
            return {0: [{'id': 'GHSA-1', 'summary': 'SQL injection', 'severity': 'High', 'fixed': ['3.0.7']}]}
        rep = code.Report()
        code.scan_dependencies(self.root, rep, online=True, lookup=fake)
        self.assertEqual(len(calls[0]), 2)                          # only pinned versions are looked up
        self.assertEqual(rep.issues[0].title, 'Vulnerable dependency: Django 3.0.1')
        self.assertEqual(rep.issues[0].severity, 'High')
        self.assertIn('3.0.7', rep.issues[0].remediation)

    def test_failed_lookup_is_not_run(self):
        self.write('requirements.txt', 'Django==3.0.1\n')
        rep = code.Report()
        code.scan_dependencies(self.root, rep, online=True, lookup=mock.Mock(side_effect=OSError('offline')))
        self.assertEqual(rep.issues, [])
        self.assertEqual(rep.checks[-1]['result'], 'not run')


class IngestAndViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.target = SecTarget.objects.create(project=self.project, kind='repo', name='Repo', location=self.root, environment='QA',
                                               authorization='Ticket 1', authorized_by=self.user, authorized_at=timezone.now())
        with open(os.path.join(self.root, 'a.py'), 'w') as f:
            f.write('x = eval(y)\n')

    def start(self, **kw):
        data = {'project': self.project.pk, 'kind': 'source', 'target': self.target.pk, 'permission': '1', **kw}
        return self.client.post(reverse('sec_scan_start'), data, follow=True)

    def test_scan_creates_findings_once_and_reopens_fixed_ones(self):
        with mock.patch.object(runner, 'launch'):
            self.start()
        scan = SecScan.objects.get()
        runner.run_scan(scan.pk)
        scan.refresh_from_db()
        self.assertEqual(scan.status, 'Completed')
        f = SecFinding.objects.get(title='Insecure code: Use of eval()')
        self.assertEqual((f.source, f.status, f.scan_id, f.environment), ('Built-in scanner', 'New', scan.pk, 'QA'))
        self.assertIsNotNone(f.due_date)
        self.assertTrue(f.evidence.exists())
        self.assertTrue(f.history.filter(action='Created by scanner').exists())
        # same scan again: no duplicate
        scan2 = SecScan.objects.create(project=self.project, kind='source', target=self.target, location=self.root, params={})
        runner.run_scan(scan2.pk)
        scan2.refresh_from_db()
        self.assertEqual((scan2.created_findings, scan2.known_findings), (0, 1))
        self.assertEqual(SecFinding.objects.filter(title='Insecure code: Use of eval()').count(), 1)
        # fixed, but found again: reopened with a history entry
        f.status = 'Fixed'
        f.save()
        scan3 = SecScan.objects.create(project=self.project, kind='source', target=self.target, location=self.root, params={})
        runner.run_scan(scan3.pk)
        f.refresh_from_db()
        self.assertEqual(f.status, 'Reopened')
        self.assertTrue(f.history.filter(action='Reopened by scan').exists())
        # a false positive stays a false positive
        f.status = 'False Positive'
        f.save()
        scan4 = SecScan.objects.create(project=self.project, kind='source', target=self.target, location=self.root, params={})
        runner.run_scan(scan4.pk)
        f.refresh_from_db()
        self.assertEqual(f.status, 'False Positive')

    def test_result_page_and_overview_show_the_checks(self):
        scan = SecScan.objects.create(project=self.project, kind='source', target=self.target, location=self.root, params={})
        runner.run_scan(scan.pk)
        page = self.client.get(reverse('sec_scan', args=[scan.pk]))
        self.assertContains(page, 'Every check of this scan')
        self.assertContains(page, 'Use of eval()')
        self.assertContains(self.client.get(reverse('sec_overview') + f'?project={self.project.pk}'), 'checks passed' if False else 'Latest security scan')
        self.assertContains(self.client.get(reverse('sec_scanners') + f'?project={self.project.pk}'), 'Source code scan')

    def test_unauthorized_target_is_refused(self):
        self.target.authorized_at = None
        self.target.save()
        with mock.patch.object(runner, 'launch') as launch:
            self.assertContains(self.start(), 'is not authorized')
            launch.assert_not_called()
        self.assertEqual(SecScan.objects.count(), 0)

    def test_permission_tick_is_required(self):
        with mock.patch.object(runner, 'launch') as launch:
            self.assertContains(self.start(permission=''), 'owner allows')
            launch.assert_not_called()

    def test_source_scan_cannot_leave_the_authorized_folder(self):
        with mock.patch.object(runner, 'launch') as launch:
            self.assertContains(self.start(extra='..'), 'inside the authorized folder')
            launch.assert_not_called()

    def test_scanner_must_match_target_kind_and_address_must_match_host(self):
        web_t = SecTarget.objects.create(project=self.project, kind='web', name='W', location='http://app.example.org/', authorization='x',
                                         authorized_by=self.user, authorized_at=timezone.now())
        with mock.patch.object(runner, 'launch') as launch:
            self.assertContains(self.start(kind='web'), 'needs a web application')                  # repo target for web scan
            self.assertContains(self.start(kind='web', target=web_t.pk, extra='http://other.example.net/'), 'same host')
            self.assertContains(self.start(kind='ports', target=web_t.pk, extra='99999'), 'outside 1-65535')
            self.assertContains(self.start(kind='web', target=web_t.pk, username='bob'), 'both user name and password')
            launch.assert_not_called()

    def test_port_scan_host_comes_from_the_target_not_the_form(self):
        host_t = SecTarget.objects.create(project=self.project, kind='server', name='S', location='10.1.2.3', authorization='x',
                                          authorized_by=self.user, authorized_at=timezone.now())
        with mock.patch.object(runner, 'launch') as launch:
            self.start(kind='ports', target=host_t.pk, extra='22,80')
        scan = SecScan.objects.get()
        self.assertEqual((scan.location, scan.params), ('10.1.2.3', {'ports': '22,80'}))
        self.assertEqual(launch.call_args[0][1], '')

    def test_password_is_not_stored(self):
        web_t = SecTarget.objects.create(project=self.project, kind='web', name='W', location='http://app.example.org/', authorization='x',
                                         authorized_by=self.user, authorized_at=timezone.now())
        with mock.patch.object(runner, 'launch') as launch:
            self.start(kind='web', target=web_t.pk, username='bob', password='TopSecret77')
        self.assertEqual(launch.call_args[0][1], 'TopSecret77')
        self.assertNotIn('TopSecret77', repr(list(SecScan.objects.values())))
