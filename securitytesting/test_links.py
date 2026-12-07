import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from unittest import mock

from projects.models import Project

from . import linkcheck, views
from .models import SecLinkResult, SecLinkScan

HITS = []


class Site(BaseHTTPRequestHandler):
    """Tiny app: /login/ form, pages only visible after login, one dead link, one logout link."""
    def log_message(self, *a):
        pass

    def _send(self, code, body='', ctype='text/html', headers=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body.encode())

    def _authed(self):
        return 'sid=ok' in (self.headers.get('Cookie') or '')

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        HITS.append((self.command, self.path))
        p = self.path.split('?')[0]
        if p == '/login/':
            return self._send(200, '<form method="post" action="/login/"><input type="hidden" name="csrf" value="tok1">'
                                   '<input name="username"><input type="password" name="password"><button>Go</button></form>')
        if not self._authed():
            return self._send(302, '', headers={'Location': '/login/'})
        if p == '/':
            return self._send(200, '<a href="/a/">A</a> <a href="/dead/">Dead page</a> <a href="/logout/">Sign out</a> '
                                   '<a href="/delete/5/">Delete</a> <img src="/missing.png"> <a href="mailto:x@y.z">m</a> '
                                   '<a href="http://127.0.0.1:1/external">ext</a> <a href="/old/">old</a>')
        if p == '/a/':
            return self._send(200, '<a href="/">home</a> <a href="/dead/">again</a> <a href="/b/#frag">B</a>')
        if p == '/b/':
            return self._send(200, '<p>no links</p>')
        if p == '/old/':
            return self._send(301, '', headers={'Location': '/b/'})
        if p == '/boom/':
            return self._send(500, 'x')
        return self._send(404, 'nope')

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        form = parse_qs(self.rfile.read(n).decode())
        HITS.append(('POST', self.path))
        if form.get('username') == ['bob'] and form.get('password') == ['pw1'] and form.get('csrf') == ['tok1']:
            return self._send(302, '', headers={'Location': '/', 'Set-Cookie': 'sid=ok; Path=/'})
        return self._send(200, '<form method="post"><input name="username"><input type="password" name="password"></form>')


class CrawlTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = HTTPServer(('127.0.0.1', 0), Site)
        cls.base = f'http://127.0.0.1:{cls.srv.server_address[1]}'
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        super().tearDownClass()

    def setUp(self):
        HITS.clear()

    def run_crawl(self, user='bob', pw='pw1', **kw):
        return linkcheck.crawl(self.base + '/', user, pw, delay=0, timeout=5, **kw)

    def test_login_then_whole_site_is_walked_and_broken_links_found(self):
        out = self.run_crawl()
        self.assertTrue(out['ok'] and out['logged_in'])
        res = out['results']
        broken = {u.replace(self.base, '') for u, r in res.items() if linkcheck.is_broken(r)}
        self.assertEqual(broken, {'/dead/', '/missing.png'})
        self.assertEqual(res[self.base + '/dead/']['status'], 404)
        self.assertEqual(res[self.base + '/dead/']['count'], 2)               # linked from two pages
        self.assertIn(self.base + '/b/', res)                                 # fragment stripped, page reached through /a/
        self.assertEqual(res[self.base + '/old/']['final_url'], self.base + '/b/')   # redirect noticed, not broken
        self.assertFalse(linkcheck.is_broken(res[self.base + '/old/']))

    def test_logout_and_delete_links_are_never_opened(self):
        out = self.run_crawl()
        opened = [p for _, p in HITS]
        self.assertNotIn('/logout/', opened)
        self.assertNotIn('/delete/5/', opened)
        self.assertTrue(out['results'][self.base + '/logout/']['skipped'])
        self.assertTrue(all(m in ('GET', 'HEAD') or p == '/login/' for m, p in HITS))     # only the login is a POST

    def test_external_links_and_mailto_skipped_by_default(self):
        out = self.run_crawl()
        self.assertNotIn('127.0.0.1:1', ''.join(p for _, p in HITS))
        self.assertTrue(out['results']['http://127.0.0.1:1/external']['skipped'])
        self.assertFalse(any(u.startswith('mailto') for u in out['results']))

    def test_external_link_checked_on_request_and_reported(self):
        out = self.run_crawl(include_external=True)
        r = out['results']['http://127.0.0.1:1/external']
        self.assertTrue(linkcheck.is_broken(r))
        self.assertTrue(r['error'])

    def test_wrong_password_is_reported_not_crawled(self):
        out = self.run_crawl(pw='nope')
        self.assertFalse(out['ok'])
        self.assertIn('Login did not work', out['message'])
        self.assertEqual(out['results'], {})

    def test_without_login_the_redirect_to_login_page_is_what_is_seen(self):
        out = self.run_crawl(user='', pw='')
        self.assertFalse(out['logged_in'])
        self.assertNotIn(self.base + '/a/', out['results'])

    def test_every_discovered_page_is_crawled_with_no_page_limit(self):
        out = self.run_crawl()
        self.assertFalse(out['limit_hit'])
        self.assertEqual(out['pages'], 5)        # /, /a/, /dead/, /old/, /b/ - every page the site has, none skipped for a page limit

    def test_safety_limit_on_total_addresses_is_honest(self):
        out = self.run_crawl(max_links=2)
        self.assertTrue(out['limit_hit'])
        self.assertTrue(any(r['skipped'] for r in out['results'].values()))

    def test_login_form_is_never_posted_to_another_site(self):
        c = linkcheck.Client()
        with mock.patch.object(c, 'fetch', return_value={'status': 200, 'final_url': self.base + '/login/', 'body':
                '<form method="post" action="http://evil.example/steal"><input name="u"><input type="password" name="p"></form>',
                'ctype': 'text/html', 'error': ''}):
            ok, msg, _ = linkcheck.login(c, self.base + '/', 'bob', 'pw1')
        self.assertFalse(ok)
        self.assertIn('different site', msg)

    def test_connection_refused_is_reported_in_words(self):
        r = linkcheck.Client(timeout=3).check('http://127.0.0.1:1/x')
        self.assertIn('refused', r['error'].lower())


class ViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P')

    def post(self, **kw):
        data = {'project': self.project.pk, 'start_url': 'http://127.0.0.1:9/', 'permission': '1', **kw}
        return self.client.post(reverse('sec_link_start'), data, follow=True)

    def test_needs_permission_tick_and_both_credentials_and_valid_url(self):
        with mock.patch.object(views, '_launch') as launch:
            self.assertContains(self.post(permission=''), 'allowed to check')
            self.assertContains(self.post(username='bob'), 'both user name and password')
            self.assertContains(self.post(start_url='ftp://x/'), 'must start with http')
            launch.assert_not_called()
        self.assertEqual(SecLinkScan.objects.count(), 0)

    def test_start_saves_username_but_never_the_password(self):
        with mock.patch.object(views, '_launch') as launch:
            self.post(username='bob', password='SuperSecret99')
        scan = SecLinkScan.objects.get()
        self.assertEqual(scan.username, 'bob')
        self.assertEqual(launch.call_args[0][1], 'SuperSecret99')               # handed to the worker only
        self.assertNotIn('SuperSecret99', repr(list(SecLinkScan.objects.values())))

    def test_only_one_running_check_per_project(self):
        SecLinkScan.objects.create(project=self.project, start_url='http://a/', status='Running')
        views._THREADS.clear()
        # a Running row without a live thread is stale and is closed, so a new one may start
        with mock.patch.object(views, '_launch'):
            self.post()
        self.assertEqual(SecLinkScan.objects.count(), 2)                       # the stale one was closed and the new one created
        self.assertTrue(SecLinkScan.objects.filter(status='Interrupted').exists())
        SecLinkScan.objects.all().delete()
        live = SecLinkScan.objects.create(project=self.project, start_url='http://a/', status='Running')
        t = mock.Mock(is_alive=lambda: True)
        views._THREADS[live.pk] = t
        with mock.patch.object(views, '_launch') as launch:
            self.assertContains(self.post(), 'already running')
            launch.assert_not_called()
        views._THREADS.clear()

    def test_end_to_end_run_saves_results_and_pages_render(self):
        srv = HTTPServer(('127.0.0.1', 0), Site)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f'http://127.0.0.1:{srv.server_address[1]}/'
        scan = SecLinkScan.objects.create(project=self.project, start_url=base, username='bob')
        with mock.patch.object(linkcheck.time, 'sleep'):
            views.run_scan(scan.pk, 'pw1')
        scan.refresh_from_db()
        self.assertEqual((scan.status, scan.broken, scan.logged_in), ('Completed', 2, True))
        self.assertEqual(SecLinkResult.objects.filter(scan=scan, broken=True).count(), 2)
        page = self.client.get(reverse('sec_link_scan', args=[scan.pk]))
        self.assertContains(page, '/dead/')
        self.assertContains(page, 'Page not found')
        self.assertNotContains(page, 'pw1')
        self.assertContains(self.client.get(reverse('sec_links') + f'?project={self.project.pk}'), base)

    def test_failed_login_marks_the_scan_failed_with_the_reason(self):
        srv = HTTPServer(('127.0.0.1', 0), Site)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        scan = SecLinkScan.objects.create(project=self.project, start_url=f'http://127.0.0.1:{srv.server_address[1]}/', username='bob')
        views.run_scan(scan.pk, 'wrong')
        scan.refresh_from_db()
        self.assertEqual(scan.status, 'Failed')
        self.assertIn('Login did not work', scan.message)
