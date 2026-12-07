"""Broken-link crawler: log in (optional), walk every page of one web application, and report each link that fails.

Only the standard library is used. The crawler only ever sends GET/HEAD requests and refuses links whose address looks like
logout / delete / remove, so a logged-in crawl does not sign itself out or change data. The password is used for the login
request only; it is never returned or stored by this module.
"""
import http.cookiejar
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

UA = 'BaigNova-LinkChecker/1.0'
MAX_BODY = 3_000_000
RISKY = re.compile(r'(log[-_]?out|sign[-_]?out|sign[-_]?off|delete|remove|destroy|deactivate|unsubscribe|revoke|purge|clear[-_]?all)', re.I)
LOGIN_PATHS = ['/login/', '/accounts/login/', '/login', '/signin', '/sign-in', '/user/login', '/auth/login']
SKIP_SCHEMES = ('mailto:', 'tel:', 'javascript:', 'data:', 'sms:', 'whatsapp:', 'blob:', 'about:')


class _Page(HTMLParser):
    """Collects links (a, img, script, link, iframe, source) and forms of one HTML page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.forms = [], []          # links: (kind, url, text)
        self._a, self._text, self._form = None, [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'a' and a.get('href'):
            self._a, self._text = a['href'], []
        elif tag == 'img' and a.get('src'):
            self.links.append(('image', a['src'], a.get('alt', '')))
        elif tag == 'script' and a.get('src'):
            self.links.append(('script', a['src'], ''))
        elif tag == 'link' and a.get('href') and (a.get('rel') or '').lower() in ('stylesheet', 'icon', 'shortcut icon'):
            self.links.append(('stylesheet' if 'style' in (a.get('rel') or '').lower() else 'icon', a['href'], ''))
        elif tag in ('iframe', 'source', 'video', 'audio') and a.get('src'):
            self.links.append(('embed', a['src'], ''))
        elif tag == 'form':
            self._form = {'action': a.get('action', ''), 'method': (a.get('method') or 'get').lower(), 'inputs': []}
            self.forms.append(self._form)
        elif tag in ('input', 'select', 'textarea') and self._form is not None and a.get('name'):
            self._form['inputs'].append({'name': a['name'], 'type': (a.get('type') or 'text').lower(), 'value': a.get('value', '')})

    def handle_data(self, data):
        if self._a is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self._a is not None:
            self.links.append(('link', self._a, ' '.join(''.join(self._text).split())[:120]))
            self._a = None
        elif tag == 'form':
            self._form = None


def parse_html(html):
    p = _Page()
    try:
        p.feed(html)
        p.close()
    except Exception:       # broken markup must not stop the crawl
        pass
    return p.links, p.forms


def origin(url):
    u = urllib.parse.urlsplit(url)
    port = u.port or (443 if u.scheme == 'https' else 80)
    return (u.scheme, (u.hostname or '').lower(), port)


def normalise(base, href):
    """Absolute http(s) URL without the #fragment, or None for links that are not web addresses."""
    href = (href or '').strip()
    if not href or href.startswith('#') or href.lower().startswith(SKIP_SCHEMES):
        return None
    url = urllib.parse.urljoin(base, href)
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ('http', 'https') or not u.hostname:
        return None
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path or '/', u.query, ''))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _textual(ctype):
    return not ctype or any(t in ctype for t in ('html', 'text/', 'json', 'xml', 'javascript'))


class Client:
    def __init__(self, timeout=15, verify_ssl=True):
        self.jar = http.cookiejar.CookieJar()
        ctx = None if verify_ssl else ssl._create_unverified_context()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar)]
        if ctx:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        self.opener = urllib.request.build_opener(*handlers)
        self.noredirect = urllib.request.build_opener(*handlers, _NoRedirect())
        self.timeout = timeout

    def fetch(self, url, method='GET', data=None, want_body=True, headers=None, follow=True):
        """-> dict(status, final_url, ctype, body, error, ms). Never raises."""
        t0 = time.time()
        req = urllib.request.Request(url, data=data, method=method, headers={'User-Agent': UA, 'Accept': '*/*', **(headers or {})})
        out = {'status': None, 'final_url': url, 'ctype': '', 'body': '', 'error': '', 'headers': []}
        try:
            with (self.opener if follow else self.noredirect).open(req, timeout=self.timeout) as r:
                out.update(status=r.status, final_url=r.geturl(), ctype=(r.headers.get('Content-Type') or '').lower(), headers=list(r.headers.items()))
                if want_body and method in ('GET', 'POST') and _textual(out['ctype']):
                    raw = r.read(MAX_BODY)
                    cs = r.headers.get_content_charset() or 'utf-8'
                    out['body'] = raw.decode(cs, errors='replace')
        except urllib.error.HTTPError as e:
            out.update(status=e.code, final_url=e.geturl() or url, ctype=(e.headers.get('Content-Type') or '').lower(), headers=list(e.headers.items()))
            if want_body and method == 'GET' and _textual(out['ctype']):
                try:
                    out['body'] = e.read(MAX_BODY).decode(e.headers.get_content_charset() or 'utf-8', errors='replace')
                except Exception:   # noqa: BLE001
                    pass
            e.close()
        except urllib.error.URLError as e:
            out['error'] = _reason(e.reason)
        except (socket.timeout, TimeoutError):
            out['error'] = 'Timed out'
        except Exception as e:      # noqa: BLE001 - a crawler reports, it does not crash
            out['error'] = f'{type(e).__name__}: {e}'[:200]
        out['ms'] = round((time.time() - t0) * 1000)
        return out

    def check(self, url):
        """Status of a non-page link: HEAD first, GET when the server refuses HEAD."""
        r = self.fetch(url, 'HEAD')
        if r['error'] or (r['status'] or 0) >= 400:
            r = self.fetch(url, 'GET', want_body=False)
        return r


def _reason(reason):
    text = str(reason)
    if isinstance(reason, ssl.SSLCertVerificationError) or 'CERTIFICATE_VERIFY_FAILED' in text:
        return 'Certificate not trusted (tick "ignore certificate errors" for internal sites)'
    if isinstance(reason, socket.gaierror) or 'getaddrinfo' in text or 'Name or service' in text:
        return 'Host name not found'
    if 'refused' in text.lower() or '10061' in text:
        return 'Connection refused'
    if 'timed out' in text.lower():
        return 'Timed out'
    return text[:200]


# ------------------------------------------------------------------ login
def _login_form(forms):
    for f in forms:
        if any(i['type'] == 'password' for i in f['inputs']):
            return f
    return None


def login(client, start_url, username, password, login_url=''):
    """Fill the login form of the application and submit it. -> (ok, message, landing_url)"""
    base = origin(start_url)
    root = f'{base[0]}://{urllib.parse.urlsplit(start_url).netloc}'
    candidates = [login_url] if login_url else [start_url] + [root + p for p in LOGIN_PATHS]
    form, page_url = None, None
    for cand in candidates:
        r = client.fetch(cand)
        if r['status'] and r['status'] < 400 and r['body']:
            _, forms = parse_html(r['body'])
            form = _login_form(forms)
            if form:
                page_url = r['final_url']
                break
    if not form:
        return False, 'No login form (a form with a password box) was found. Give the login page address in "Login page".', None
    fields, user_set, pw_set = {}, False, False
    for i in form['inputs']:
        if i['type'] in ('submit', 'button', 'image', 'reset', 'file'):
            continue
        if i['type'] == 'password' and not pw_set:
            fields[i['name']] = password
            pw_set = True
        elif i['type'] in ('text', 'email', 'tel') and not user_set and (
                re.search(r'user|email|login|name', i['name'], re.I) or not any(x['type'] in ('text', 'email') for x in form['inputs'] if x is not i)):
            fields[i['name']] = username
            user_set = True
        elif i['type'] in ('checkbox', 'radio'):
            continue
        else:
            fields[i['name']] = i['value']
    if not user_set:
        return False, 'The login form has no user name box that could be recognised.', None
    action = normalise(page_url, form['action'] or page_url)
    if not action:
        return False, 'The login form action is not a web address.', None
    if origin(action) != base:
        return False, 'The login form sends the password to a different site. Refused for safety.', None
    body = urllib.parse.urlencode(fields).encode()
    r = client.fetch(action, 'POST', data=body)
    if r['error'] or (r['status'] or 0) >= 400:
        return False, f"Login request failed: {r['error'] or r['status']}.", None
    _, after = parse_html(r['body'])
    if _login_form(after):
        return False, 'Login did not work: the login form is shown again (wrong user name or password?).', None
    return True, 'Logged in.', r['final_url']


# ------------------------------------------------------------------ crawl
def crawl(start_url, username='', password='', login_url='', max_pages=200, include_external=False, verify_ssl=True,
          delay=0.15, timeout=15, max_links=3000, should_stop=lambda: False, progress=lambda **k: None):
    """Walk the application. Returns {'ok', 'message', 'logged_in', 'results': {url: rec}, 'pages', 'limit_hit'}.

    rec = {kind, status, error, ms, final_url, found_on, count, text, skipped}.
    """
    client = Client(timeout=timeout, verify_ssl=verify_ssl)
    home = origin(start_url)
    logged_in, seeds = False, [normalise(start_url, start_url)]
    if username or password:
        ok, msg, landing = login(client, start_url, username, password, login_url)
        if not ok:
            return {'ok': False, 'message': msg, 'logged_in': False, 'results': {}, 'pages': 0, 'limit_hit': False}
        logged_in = True
        if landing and origin(landing) == home:
            seeds.insert(0, normalise(landing, landing))

    results, queue, seen_pages, pages = {}, [], set(), 0
    limit_hit = False

    def note(url, kind, found_on, text):
        rec = results.get(url)
        if rec:
            rec['count'] += 1
            return False
        results[url] = {'kind': kind, 'status': None, 'error': '', 'ms': 0, 'final_url': url, 'found_on': found_on, 'count': 1,
                        'text': text, 'skipped': ''}
        return True

    for s in seeds:
        if s and s not in results:
            note(s, 'page', '(start)', '')
            queue.append((s, True))

    while queue and not should_stop():
        url, is_page = queue.pop(0)
        rec = results[url]
        if len(results) > max_links:
            limit_hit = True
            break
        if is_page and pages >= max_pages:
            limit_hit = True
            rec['skipped'] = f'Not crawled: page limit of {max_pages} reached'
            continue
        if RISKY.search(urllib.parse.unquote(url)):
            rec['skipped'] = 'Not opened: address looks like logout / delete, which could change data or end the session'
            continue
        same = origin(url) == home
        if not same and not include_external:
            rec['skipped'] = 'External link, not checked'
            continue
        r = client.fetch(url) if (is_page and same) else client.check(url)
        rec.update(status=r['status'], error=r['error'], ms=r['ms'], final_url=r['final_url'])
        if is_page and same:
            pages += 1
            if r['body'] and 'html' in (r['ctype'] or 'html') and (r['status'] or 0) < 400 and origin(r['final_url']) == home:
                links, _ = parse_html(r['body'])
                for kind, href, text in links:
                    u = normalise(r['final_url'], href)
                    if not u:
                        continue
                    if note(u, kind, url, text):
                        queue.append((u, kind == 'link' and origin(u) == home))
        progress(pages=pages, links=len(results), broken=sum(1 for x in results.values() if is_broken(x)), current=url)
        if delay:
            time.sleep(delay)
    return {'ok': True, 'message': '', 'logged_in': logged_in, 'results': results, 'pages': pages, 'limit_hit': limit_hit}


def is_broken(rec):
    if rec.get('skipped'):
        return False
    if rec.get('error'):
        return True
    st = rec.get('status')
    return st is not None and st >= 400


def describe(rec):
    """Plain-language reason shown next to a failing link."""
    if rec.get('error'):
        return rec['error']
    st = rec.get('status')
    return {400: 'Bad request', 401: 'Login required (session may have expired)', 403: 'Forbidden: this login is not allowed here',
            404: 'Page not found', 405: 'Method not allowed', 408: 'Request timeout', 410: 'Gone (removed)', 429: 'Too many requests (rate limited)',
            500: 'Server error', 502: 'Bad gateway', 503: 'Service unavailable', 504: 'Gateway timeout'}.get(st, f'HTTP {st}' if st and st >= 400 else '')
