"""Web security scanner. Passive checks read what the site already sends (headers, cookies, TLS, forms, error pages); exposure checks
ask for well-known sensitive files and accept a hit only when the content matches (no guessing from the status code); the optional
active checks add a harmless marker to query parameters. Only GET / HEAD / OPTIONS requests are ever sent."""
import random
import re
import socket
import ssl
import string
import urllib.parse
from datetime import datetime, timezone

from .. import linkcheck
from .base import Issue, Report

SESSION_NAME = re.compile(r'sess|sid|token|auth|jwt|login', re.I)
CSRF_NAME = re.compile(r'csrf|xsrf|token|nonce|authenticity|requestverification', re.I)
SQL_ERRORS = re.compile(r'(you have an error in your sql syntax|warning: mysql|unclosed quotation mark|quoted string not properly terminated|'
                        r'ORA-\d{5}|SQLSTATE\[|psycopg2\.errors|sqlite3\.OperationalError|pg_query\(\)|unterminated quoted string|'
                        r'syntax error at or near|System\.Data\.SqlClient)', re.I)
TRACE_RE = re.compile(r'(Traceback \(most recent call last\)|at [\w.$]+\([\w]+\.java:\d+\)|Stack trace:|System\.[A-Za-z.]+Exception|'
                      r'You\'re seeing this error because you have <code>DEBUG = True)', re.I)
REDIRECT_PARAMS = re.compile(r'^(next|url|redirect|redirect_uri|return|returnurl|return_to|continue|dest|destination|goto)$', re.I)

# path, validator(body, ctype) -> bool, severity, title, why
SENSITIVE = [
    ('/.git/HEAD', lambda b, c: b.lstrip().startswith('ref:'), 'High', 'Git repository exposed', 'The source code history can be downloaded, including old passwords and keys.'),
    ('/.env', lambda b, c: bool(re.search(r'^[A-Z][A-Z0-9_]{2,}=.+', b, re.M)) and bool(re.search(r'(KEY|SECRET|PASSWORD|TOKEN|DB_|DATABASE)', b)), 'High', 'Environment file (.env) exposed', 'It usually contains database passwords and API keys.'),
    ('/.htpasswd', lambda b, c: bool(re.search(r'^\w+:(\$apr1\$|\{SHA\}|\$2[aby]\$|[\w./]{13})', b, re.M)), 'High', '.htpasswd file exposed', 'It holds password hashes that can be cracked offline.'),
    ('/actuator/env', lambda b, c: '"propertySources"' in b, 'High', 'Spring Boot actuator /env exposed', 'It reveals configuration values and can leak credentials.'),
    ('/console', lambda b, c: 'Werkzeug' in b and 'console' in b.lower(), 'Critical', 'Werkzeug debug console exposed', 'It allows running Python code on the server.'),
    ('/phpinfo.php', lambda b, c: 'PHP Version' in b or 'phpinfo()' in b, 'Medium', 'phpinfo() page exposed', 'It reveals server configuration and versions to attackers.'),
    ('/server-status', lambda b, c: 'Apache Server Status' in b, 'Medium', 'Apache server-status exposed', 'It reveals request URLs and client addresses.'),
    ('/.git/config', lambda b, c: '[core]' in b, 'High', 'Git configuration exposed', 'It reveals the repository location and may contain credentials.'),
    ('/.DS_Store', lambda b, c: b.startswith('\x00\x00\x00\x01Bud1'), 'Low', '.DS_Store file exposed', 'It lists file names of the directory on the developer machine.'),
    ('/WEB-INF/web.xml', lambda b, c: '<web-app' in b, 'High', 'WEB-INF/web.xml exposed', 'It reveals the application configuration.'),
    ('/swagger.json', lambda b, c: '"swagger"' in b or '"openapi"' in b, 'Low', 'API documentation (swagger.json) publicly readable', 'It lists every endpoint, which helps an attacker. Restrict it if the API is not public.'),
    ('/openapi.json', lambda b, c: '"openapi"' in b, 'Low', 'API documentation (openapi.json) publicly readable', 'It lists every endpoint, which helps an attacker. Restrict it if the API is not public.'),
]
BACKUPS = ['/backup.zip', '/backup.sql', '/db.sql', '/dump.sql', '/database.sql', '/site.zip', '/www.zip', '/backup.tar.gz', '/config.php.bak', '/web.config.bak']
LISTING_DIRS = ['/uploads/', '/files/', '/backup/', '/backups/', '/static/', '/media/', '/logs/']


def _hdr(r, name):
    name = name.lower()
    return [v for k, v in r.get('headers', []) if k.lower() == name]


def _random(n=8):
    return ''.join(random.choices(string.ascii_lowercase, k=n))


def _tls(host, port, rep, asset):
    """Certificate validity and negotiated protocol."""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=8) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
            cert, version = s.getpeercert(), s.version()
    except ssl.SSLCertVerificationError as e:
        rep.failed('TLS certificate trusted', Issue(
            title='TLS certificate is not trusted', severity='Medium', area='web', asset=asset, owasp='A04:2025 Cryptographic Failures', cwe='CWE-295',
            description=f'The certificate could not be verified: {e.verify_message}.', module='TLS',
            impact='Browsers show a warning and users can be tricked into accepting a forged certificate.',
            remediation='Install a certificate from a trusted authority (or add the internal CA to the clients), valid for this host name.',
            evidence=str(e.verify_message)), str(e.verify_message))
        return
    except (OSError, ssl.SSLError) as e:
        rep.not_run('TLS certificate', f'could not connect with TLS: {e}')
        return
    rep.passed('TLS certificate trusted', f'protocol {version}')
    try:
        end = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert['notAfter']), tz=timezone.utc)
        days = (end - datetime.now(timezone.utc)).days
        if days < 0:
            rep.failed('TLS certificate not expired', Issue(title='TLS certificate has expired', severity='High', area='web', asset=asset, cwe='CWE-298',
                       description=f'The certificate expired on {end:%d %b %Y}.', module='TLS', remediation='Renew the certificate.', evidence=f'notAfter {end:%Y-%m-%d}'), 'expired')
        elif days < 30:
            rep.failed('TLS certificate not expiring soon', Issue(title='TLS certificate expires within 30 days', severity='Low', area='web', asset=asset,
                       description=f'The certificate expires on {end:%d %b %Y} ({days} days).', module='TLS', remediation='Renew the certificate and automate renewal.', evidence=f'notAfter {end:%Y-%m-%d}'), f'{days} days left')
        else:
            rep.passed('TLS certificate not expiring soon', f'{days} days left')
    except (KeyError, ValueError):
        rep.not_run('TLS certificate expiry', 'the expiry date could not be read')
    if version in ('TLSv1', 'TLSv1.1', 'SSLv3'):
        rep.failed('Modern TLS version', Issue(title=f'Old TLS version negotiated ({version})', severity='Medium', area='web', asset=asset, cwe='CWE-326',
                   description=f'The server negotiated {version}.', module='TLS', remediation='Allow TLS 1.2 and 1.3 only.', evidence=version), version)
    else:
        rep.passed('Modern TLS version', f'negotiated {version}')


def _headers(r, https, rep, asset):
    csp = ' '.join(_hdr(r, 'content-security-policy'))
    checks = [
        ('Content-Security-Policy header', bool(csp), 'Medium', 'Content-Security-Policy header missing', 'CWE-1021',
         'Without a CSP the browser cannot block injected scripts, which makes cross-site scripting much worse.', 'Send a Content-Security-Policy that limits script sources.'),
        ('Clickjacking protection', bool(_hdr(r, 'x-frame-options')) or 'frame-ancestors' in csp, 'Medium', 'Clickjacking protection missing (X-Frame-Options / frame-ancestors)', 'CWE-1021',
         'Another site can show this site in a hidden frame and trick users into clicking.', 'Send X-Frame-Options: DENY (or CSP frame-ancestors).'),
        ('X-Content-Type-Options header', 'nosniff' in ' '.join(_hdr(r, 'x-content-type-options')).lower(), 'Low', 'X-Content-Type-Options: nosniff missing', 'CWE-693',
         'Browsers may guess a file type and run uploaded content as a script.', 'Send X-Content-Type-Options: nosniff.'),
        ('Referrer-Policy header', bool(_hdr(r, 'referrer-policy')), 'Low', 'Referrer-Policy header missing', 'CWE-200',
         'Full URLs (which can hold tokens or IDs) may be sent to other sites.', 'Send Referrer-Policy: strict-origin-when-cross-origin.'),
    ]
    if https:
        checks.append(('HSTS header', bool(_hdr(r, 'strict-transport-security')), 'Medium', 'Strict-Transport-Security (HSTS) header missing', 'CWE-319',
                       'A user on a hostile network can be pushed to the plain HTTP version of the site.', 'Send Strict-Transport-Security: max-age=31536000; includeSubDomains.'))
    for name, ok, sev, title, cwe, why, fix in checks:
        if ok:
            rep.passed(name)
        else:
            rep.failed(name, Issue(title=title, severity=sev, area='web', asset=asset, cwe=cwe, owasp='A02:2025 Security Misconfiguration', description=why,
                                   impact=why, remediation=fix, module='Security headers', evidence='Header not present in the response'), 'missing')
    leaks = [f'{k}: {v}' for k, v in r.get('headers', []) if k.lower() in ('x-powered-by', 'x-aspnet-version', 'x-aspnetmvc-version')
             or (k.lower() == 'server' and re.search(r'\d+\.\d+', v))]
    if leaks:
        rep.failed('Server version not disclosed', Issue(title='Server technology and version disclosed in headers', severity='Low', area='web', asset=asset, cwe='CWE-200',
                   owasp='A02:2025 Security Misconfiguration', description='The response headers name the software and its version.', module='Information disclosure',
                   impact='Attackers can look up known flaws of exactly that version.', remediation='Remove or generalise the Server and X-Powered-By headers.',
                   evidence='\n'.join(leaks)), '; '.join(leaks))
    else:
        rep.passed('Server version not disclosed')


def _cookies(r, https, rep, asset):
    cookies = _hdr(r, 'set-cookie')
    if not cookies:
        rep.passed('Cookie flags', 'no cookie was set by this page')
        return
    problems = []
    for c in cookies:
        name = c.split('=', 1)[0].strip()
        flags = c.lower()
        if 'httponly' not in flags:
            problems.append((name, 'HttpOnly', 'Medium' if SESSION_NAME.search(name) else 'Low', 'CWE-1004'))
        if https and 'secure' not in flags:
            problems.append((name, 'Secure', 'Medium' if SESSION_NAME.search(name) else 'Low', 'CWE-614'))
        if 'samesite' not in flags:
            problems.append((name, 'SameSite', 'Low', 'CWE-1275'))
    if not problems:
        rep.passed('Cookie flags', f'{len(cookies)} cookie(s) set with HttpOnly, Secure and SameSite')
        return
    for flag in sorted({p[1] for p in problems}):
        rows = [p for p in problems if p[1] == flag]
        sev = 'Medium' if any(p[2] == 'Medium' for p in rows) else 'Low'
        rep.failed(f'Cookie {flag} flag', Issue(
            title=f'Cookie without the {flag} flag', severity=sev, area='web', asset=asset, cwe=rows[0][3], owasp='A02:2025 Security Misconfiguration', module='Cookies',
            description=f'These cookies are set without {flag}: ' + ', '.join(p[0] for p in rows) + '.',
            impact={'HttpOnly': 'A script injected into the page can steal the cookie.', 'Secure': 'The cookie can be sent over plain HTTP and be intercepted.',
                    'SameSite': 'The cookie is sent on requests started by other sites (cross-site request forgery).'}[flag],
            remediation=f'Set the {flag} attribute on these cookies.', evidence='Cookie names: ' + ', '.join(p[0] for p in rows)), ', '.join(p[0] for p in rows))


def _forms(pages, rep, asset):
    http_pw, no_csrf = [], []
    for url, forms in pages:
        for f in forms:
            names = ' '.join(i['name'] for i in f['inputs'])
            if any(i['type'] == 'password' for i in f['inputs']) and url.startswith('http://'):
                http_pw.append(url)
            if f['method'] == 'post' and not CSRF_NAME.search(names):
                no_csrf.append(url)
    if http_pw:
        rep.failed('Password form over HTTPS', Issue(title='Password form served over plain HTTP', severity='High', area='web', asset=asset, cwe='CWE-319',
                   owasp='A04:2025 Cryptographic Failures', description='A page with a password box is delivered without TLS.', module='Forms',
                   impact='Passwords can be read by anyone on the network path.', remediation='Serve the whole site over HTTPS.', evidence='\n'.join(sorted(set(http_pw)))), 'password form on http')
    else:
        rep.passed('Password form over HTTPS')
    if no_csrf:
        rep.failed('Forms carry an anti-CSRF token', Issue(title='POST form without an anti-CSRF token (possible CSRF)', severity='Medium', area='web', asset=asset, cwe='CWE-352',
                   owasp='A01:2025 Broken Access Control', description='These forms post data but have no hidden token field. This is a passive indication: the application may protect '
                   'itself in another way (for example SameSite cookies or a header), so confirm it manually.', module='Forms',
                   impact='Another site could make a logged-in user submit this form without knowing.', remediation='Add a per-session anti-CSRF token to every state-changing form.',
                   evidence='\n'.join(sorted(set(no_csrf))[:20])), f'{len(set(no_csrf))} page(s)')
    else:
        rep.passed('Forms carry an anti-CSRF token')


def _mixed(pages_html, rep, asset):
    bad = []
    for url, html in pages_html:
        if url.startswith('https://'):
            for kind, href, _ in linkcheck.parse_html(html)[0]:
                if kind in ('script', 'stylesheet', 'embed', 'image') and href.lower().startswith('http://'):
                    bad.append(f'{url} loads {href}')
    if bad:
        rep.failed('No mixed content', Issue(title='HTTPS page loads content over plain HTTP', severity='Medium', area='web', asset=asset, cwe='CWE-319',
                   description='Scripts, styles or images are loaded over HTTP on an HTTPS page.', module='Transport', remediation='Load every resource over HTTPS.',
                   impact='An attacker on the network can replace those resources, even scripts.', evidence='\n'.join(bad[:15])), f'{len(bad)} resource(s)')
    else:
        rep.passed('No mixed content')


def _exposure(client, base, rep, asset):
    baseline = client.fetch(base + '/' + _random(12) + '.zip')
    soft404 = baseline['status'] == 200
    hits = 0
    for path, check, sev, title, why in SENSITIVE:
        r = client.fetch(base + path)
        if r['status'] == 200 and r['body'] and check(r['body'], r['ctype']):
            hits += 1
            rep.failed(f'Exposed: {path}', Issue(title=title, severity=sev, area='web', asset=asset + path, cwe='CWE-538', owasp='A02:2025 Security Misconfiguration',
                       description=f'{base + path} returned content that matches a {title.lower()}.', impact=why, module='Exposed files',
                       remediation='Remove the file from the web root or block access to it in the web server.', evidence=f'GET {path} -> 200, content signature matched'), 'found')
    rep.passed('Sensitive files (git, .env, phpinfo, actuator ...)', f'{len(SENSITIVE) - hits} of {len(SENSITIVE)} not exposed') if not hits else None
    if soft404:
        rep.not_run('Backup files', 'the site answers 200 for any address, so a backup file cannot be told apart reliably')
    else:
        found = []
        for path in BACKUPS:
            r = client.fetch(base + path, 'HEAD')
            if r['status'] == 200 and 'html' not in r['ctype']:
                found.append(path)
        if found:
            rep.failed('Backup files', Issue(title='Backup or database dump downloadable', severity='High', area='web', asset=asset, cwe='CWE-530', owasp='A02:2025 Security Misconfiguration',
                       description='These files answer 200 with a non-page content type: ' + ', '.join(found) + '.', module='Exposed files',
                       impact='A backup holds source code or data and can be downloaded by anyone.', remediation='Remove backups from the web root.', evidence='\n'.join(f'HEAD {p} -> 200' for p in found)), ', '.join(found))
        else:
            rep.passed('Backup files', 'none of the common names answered')
    listing = []
    for d in LISTING_DIRS:
        r = client.fetch(base + d)
        if r['status'] == 200 and re.search(r'<title>\s*Index of /', r['body'], re.I):
            listing.append(d)
    if listing:
        rep.failed('Directory listing', Issue(title='Directory listing enabled', severity='Medium', area='web', asset=asset, cwe='CWE-548', owasp='A02:2025 Security Misconfiguration',
                   description='The server lists the files of: ' + ', '.join(listing) + '.', module='Exposed files', impact='Anyone can browse and download every file in these folders.',
                   remediation='Turn off directory indexing in the web server.', evidence='\n'.join(listing)), ', '.join(listing))
    else:
        rep.passed('Directory listing')


def _errors(client, base, rep, asset):
    r = client.fetch(base + '/' + _random(10) + '/')
    r2 = client.fetch(base + "/?id='\"<")
    hit = next((x for x in (r, r2) if TRACE_RE.search(x['body'] or '')), None)
    if hit:
        m = TRACE_RE.search(hit['body'])
        rep.failed('Error pages hide internals', Issue(title='Error page shows debug information', severity='Medium', area='web', asset=asset, cwe='CWE-209', owasp='A02:2025 Security Misconfiguration',
                   description='An error response contains a stack trace or the framework debug page.', module='Error handling',
                   impact='Reveals code, paths and versions, and a debug mode often allows more.', remediation='Turn debug mode off and show a generic error page.',
                   evidence=hit['body'][max(0, m.start() - 60):m.end() + 120]), 'debug output seen')
    else:
        rep.passed('Error pages hide internals')


def _methods_cors(client, url, rep, asset):
    r = client.fetch(url, 'OPTIONS', want_body=False)
    allow = ' '.join(_hdr(r, 'allow')).upper()
    if 'TRACE' in allow:
        rep.failed('HTTP TRACE disabled', Issue(title='HTTP TRACE method enabled', severity='Low', area='web', asset=asset, cwe='CWE-16', module='HTTP methods',
                   description='The server lists TRACE as an allowed method.', remediation='Disable TRACE.', evidence=f'Allow: {allow}'), 'TRACE allowed')
    else:
        rep.passed('HTTP TRACE disabled')
    evil = 'https://evil.example'
    r = client.fetch(url, headers={'Origin': evil}, want_body=False)
    acao, acac = ' '.join(_hdr(r, 'access-control-allow-origin')), ' '.join(_hdr(r, 'access-control-allow-credentials')).lower()
    if acao == evil and acac == 'true':
        rep.failed('CORS policy', Issue(title='CORS allows any origin with credentials', severity='High', area='web', asset=asset, cwe='CWE-942', owasp='A02:2025 Security Misconfiguration',
                   description='The server reflects a foreign Origin and allows credentials.', module='CORS', impact='Any website can read the logged-in user\'s data from this site.',
                   remediation='Allow only a fixed list of trusted origins.', evidence=f'Origin: {evil} -> Access-Control-Allow-Origin: {acao}, Allow-Credentials: true'), 'reflected + credentials')
    elif acao in ('*', evil):
        rep.failed('CORS policy', Issue(title='CORS allows any origin', severity='Low', area='web', asset=asset, cwe='CWE-942', description='The server allows any origin to read its responses (no credentials).',
                   module='CORS', remediation='Allow only trusted origins unless the content is meant to be public.', evidence=f'Access-Control-Allow-Origin: {acao}'), acao)
    else:
        rep.passed('CORS policy')


def _active(client, urls, rep, asset):
    """Harmless probes on pages that have query parameters: a marker for reflection and a single quote for database errors."""
    targets = [u for u in urls if urllib.parse.urlsplit(u).query][:12]
    if not targets:
        rep.not_run('Active checks (reflection, SQL error, open redirect)', 'no page with query parameters was found to test')
        return
    xss, sqli, redirects = [], [], []
    for u in targets:
        parts = urllib.parse.urlsplit(u)
        params = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        base = client.fetch(u)
        for i, (k, v) in enumerate(params):
            def with_value(val):
                q = [(a, val if j == i else b) for j, (a, b) in enumerate(params)]
                return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))
            mark = 'bnx' + _random(6)
            r = client.fetch(with_value(f'"><{mark}>'))
            if f'<{mark}>' in (r['body'] or ''):
                xss.append(f'{parts.path} parameter "{k}": marker came back unescaped')
            r = client.fetch(with_value(v + "'"))
            if SQL_ERRORS.search(r['body'] or '') and not SQL_ERRORS.search(base['body'] or ''):
                sqli.append(f'{parts.path} parameter "{k}": {SQL_ERRORS.search(r["body"]).group(0)}')
            if REDIRECT_PARAMS.match(k):
                r = client.fetch(with_value('https://evil.example/'), follow=False, want_body=False)
                if r['status'] in (301, 302, 303, 307, 308) and urllib.parse.urlsplit(' '.join(_hdr(r, 'location'))).hostname == 'evil.example':
                    redirects.append(f'{parts.path} parameter "{k}" redirects to a foreign site')
    for name, rows, issue in [
        ('Reflected input is escaped', xss, Issue(title='Possible reflected cross-site scripting', severity='High', area='web', asset=asset, cwe='CWE-79', owasp='A05:2025 Injection',
         description='A harmless marker tag put in a parameter was returned unescaped in the page. This is a strong indication; confirm it manually.', module='Active checks',
         impact='An attacker can run a script in the victim\'s browser through a crafted link.', remediation='Encode output for the HTML context and validate input.', evidence='')),
        ('Database errors not shown', sqli, Issue(title='Possible SQL injection (database error shown)', severity='High', area='web', asset=asset, cwe='CWE-89', owasp='A05:2025 Injection',
         description='A single quote in a parameter made the page show a database error. This is a strong indication; confirm it manually.', module='Active checks',
         impact='An attacker may read or change database data.', remediation='Use parameterised queries and never show database errors.', evidence='')),
        ('No open redirect', redirects, Issue(title='Open redirect', severity='Medium', area='web', asset=asset, cwe='CWE-601', owasp='A01:2025 Broken Access Control',
         description='The site redirects the user to an address taken from a parameter.', module='Active checks', impact='Used in phishing: a trusted link sends users to a hostile site.',
         remediation='Allow redirects only to relative paths or a fixed list.', evidence='')),
    ]:
        if rows:
            issue.evidence = '\n'.join(rows[:10])
            rep.failed(name, issue, f'{len(rows)} case(s)')
        else:
            rep.passed(name, f'{len(targets)} page(s) with parameters tried')


def scan(url, username='', password='', login_url='', active=False, max_pages=15, verify_ssl=True, should_stop=lambda: False):
    rep = Report()
    client = linkcheck.Client(timeout=12, verify_ssl=verify_ssl)
    u = urllib.parse.urlsplit(url)
    base = f'{u.scheme}://{u.netloc}'
    asset = base
    https = u.scheme == 'https'
    if username:
        ok, msg, landing = linkcheck.login(client, url, username, password, login_url)
        if not ok:
            rep.not_run('Log in', msg)
            return rep
        rep.passed('Log in', 'the scan sees the application as this user')
    first = client.fetch(url)
    if first['error'] or not first['status']:
        rep.not_run('Open the site', first['error'] or 'no response')
        return rep
    rep.info('Start page', f"{url} answered {first['status']}")
    if https:
        _tls(u.hostname, u.port or 443, rep, asset)
        plain = client.fetch(f'http://{u.hostname}/', want_body=False)
        if plain['error']:
            rep.passed('HTTP redirects to HTTPS', 'port 80 does not answer')
        elif plain['final_url'].startswith('https://'):
            rep.passed('HTTP redirects to HTTPS')
        else:
            rep.failed('HTTP redirects to HTTPS', Issue(title='Plain HTTP is served without redirecting to HTTPS', severity='Low', area='web', asset=asset, cwe='CWE-319', module='Transport',
                       description='http:// answers with the page itself instead of redirecting to https://.', remediation='Redirect all HTTP traffic to HTTPS.', evidence=f"http://{u.hostname}/ -> {plain['status']}"), 'no redirect')
    else:
        rep.failed('Site uses HTTPS', Issue(title='Site is served over plain HTTP (no TLS)', severity='Medium', area='web', asset=asset, cwe='CWE-319', owasp='A04:2025 Cryptographic Failures',
                   module='Transport', description='The address starts with http://, so everything (including logins) travels unencrypted.',
                   impact='Anyone on the network path can read and change the traffic.', remediation='Enable HTTPS with a valid certificate.', evidence=url), 'http')
    _headers(first, https, rep, asset)
    _cookies(first, https, rep, asset)
    _methods_cors(client, url, rep, asset)

    pages, htmls, seen, queue = [], [], {url}, [url]
    urls = []
    while queue and len(htmls) < max_pages and not should_stop():
        cur = queue.pop(0)
        r = first if cur == url else client.fetch(cur)
        if not r['body'] or 'html' not in (r['ctype'] or 'html'):
            continue
        htmls.append((cur, r['body']))
        links, forms = linkcheck.parse_html(r['body'])
        pages.append((cur, forms))
        for kind, href, _ in links:
            n = linkcheck.normalise(cur, href)
            if n and kind == 'link' and linkcheck.origin(n) == linkcheck.origin(url) and not linkcheck.RISKY.search(n) and n not in seen:
                seen.add(n)
                queue.append(n)
                urls.append(n)
    rep.info('Pages examined', f'{len(htmls)} page(s) read for forms and resources')
    _forms(pages, rep, asset)
    _mixed(htmls, rep, asset)
    _exposure(client, base, rep, asset)
    _errors(client, base, rep, asset)
    if active:
        _active(client, [url] + urls, rep, asset)
    else:
        rep.not_run('Active checks (reflection, SQL error, open redirect)', 'not selected')
    return rep
