"""Dedicated SQL injection tester. Deeper than the quick active check inside the web scan: for every query parameter it tries
three independent techniques - error-based, boolean-based and time-based - and only reports a parameter when a technique gives
a clear, repeatable signal. Every request is GET; nothing is ever written to the target."""
import re
import time
import urllib.parse

from .. import linkcheck
from .base import Issue, Report

ERROR_RE = re.compile(r'(you have an error in your sql syntax|warning: mysql|unclosed quotation mark|quoted string not properly terminated|'
                      r'ORA-\d{5}|SQLSTATE\[|psycopg2\.errors|sqlite3\.OperationalError|pg_query\(\)|unterminated quoted string|'
                      r'syntax error at or near|System\.Data\.SqlClient|SQL command not properly ended|Microsoft OLE DB Provider for ODBC Drivers)', re.I)

ERROR_PAYLOADS = ["'", '"', "' ", "\\", "')"]
BOOL_TRUE, BOOL_FALSE = "' OR '1'='1", "' OR '1'='2"
BOOL_TRUE_NUM, BOOL_FALSE_NUM = ' OR 1=1', ' OR 1=2'
# label, payload, expected delay in seconds - kept short so one parameter costs at most a few seconds
TIME_PAYLOADS = [
    ('MySQL/MariaDB', "' AND SLEEP(3)-- -", 3), ('PostgreSQL', "' AND pg_sleep(3)-- -", 3),
    ('Microsoft SQL Server', "';WAITFOR DELAY '0:0:3'--", 3), ('Numeric MySQL', ' AND SLEEP(3)', 3),
]
MAX_PARAMS = 15


def _discover(start_url, max_pages, should_stop):
    """Pages with query parameters, reached by crawling same-host links from start_url. Login must already be done on client."""
    seen, queue, out = {start_url}, [start_url], []
    pages = 0
    while queue and pages < max_pages and not should_stop():
        url = queue.pop(0)
        if urllib.parse.urlsplit(url).query:
            out.append(url)
        yield url
        pages += 1


def _params(url):
    parts = urllib.parse.urlsplit(url)
    return parts, urllib.parse.parse_qsl(parts.query, keep_blank_values=True)


def _with(parts, params, index, value):
    q = [(k, value if i == index else v) for i, (k, v) in enumerate(params)]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def scan(start_url, username='', password='', login_url='', max_pages=40, verify_ssl=True, should_stop=lambda: False):
    rep = Report()
    client = linkcheck.Client(timeout=15, verify_ssl=verify_ssl)
    if username:
        ok, msg, landing = linkcheck.login(client, start_url, username, password, login_url)
        if not ok:
            rep.not_run('Log in', msg)
            return rep
        rep.passed('Log in', 'the test runs as this user')

    home = linkcheck.origin(start_url)
    first = client.fetch(start_url)
    if first['error'] or not first['status']:
        rep.not_run('Open the start page', first['error'] or 'no response')
        return rep

    seen, queue, targets = {start_url}, [start_url], []
    pages = 0
    while queue and pages < max_pages and not should_stop():
        url = queue.pop(0)
        r = first if url == start_url else client.fetch(url)
        pages += 1
        if urllib.parse.urlsplit(url).query:
            targets.append(url)
        if not r['body'] or 'html' not in (r['ctype'] or 'html'):
            continue
        for kind, href, _ in linkcheck.parse_html(r['body'])[0]:
            n = linkcheck.normalise(url, href)
            if n and kind == 'link' and linkcheck.origin(n) == home and not linkcheck.RISKY.search(n) and n not in seen:
                seen.add(n)
                queue.append(n)
    rep.info('Pages crawled', f'{pages} page(s), {len(targets)} with query parameters')
    if not targets:
        rep.not_run('SQL injection tests', 'no page with query parameters was found to test (the tool only ever sends GET requests)')
        return rep

    cases = []
    for url in targets:
        parts, params = _params(url)
        for i, (k, _v) in enumerate(params):
            cases.append((url, parts, params, i, k))
    if len(cases) > MAX_PARAMS:
        rep.info('Parameters tested', f'{MAX_PARAMS} of {len(cases)} found (limit reached)')
        cases = cases[:MAX_PARAMS]
    else:
        rep.info('Parameters tested', str(len(cases)))

    confirmed = {}       # (path, param) -> {'techniques': [...], 'evidence': [...]}

    def mark(path, param, technique, evidence):
        row = confirmed.setdefault((path, param), {'techniques': [], 'evidence': []})
        if technique not in row['techniques']:
            row['techniques'].append(technique)
        row['evidence'].append(evidence)

    for url, parts, params, i, k in cases:
        if should_stop():
            break
        path = parts.path or '/'
        baseline = client.fetch(url)
        base_len, base_ms = len(baseline['body'] or ''), baseline['ms']
        base_has_error = bool(ERROR_RE.search(baseline['body'] or ''))

        # error-based
        if not base_has_error:
            for payload in ERROR_PAYLOADS:
                r = client.fetch(_with(parts, params, i, (params[i][1] if params[i][1] else '') + payload))
                m = ERROR_RE.search(r['body'] or '')
                if m:
                    mark(path, k, 'error-based', f'GET {path}?{k}=...{payload}  ->  {m.group(0)}')
                    break

        # boolean-based: TRUE and FALSE payloads should differ from each other, and TRUE should look like the normal page
        r_true = client.fetch(_with(parts, params, i, params[i][1] + BOOL_TRUE))
        r_false = client.fetch(_with(parts, params, i, params[i][1] + BOOL_FALSE))
        len_true, len_false = len(r_true['body'] or ''), len(r_false['body'] or '')
        if r_true['status'] == baseline['status'] and len_true != len_false and abs(len_true - base_len) <= max(20, base_len * 0.02) \
                and abs(len_true - len_false) > max(20, base_len * 0.02):
            mark(path, k, 'boolean-based', f'GET {path}?{k}=...: true-condition page ({len_true} bytes) matches the normal page, '
                                           f'false-condition page ({len_false} bytes) is different')
        else:
            r_true2 = client.fetch(_with(parts, params, i, (params[i][1] or '0') + BOOL_TRUE_NUM))
            r_false2 = client.fetch(_with(parts, params, i, (params[i][1] or '0') + BOOL_FALSE_NUM))
            len_t2, len_f2 = len(r_true2['body'] or ''), len(r_false2['body'] or '')
            if r_true2['status'] == baseline['status'] and abs(len_t2 - base_len) <= max(20, base_len * 0.02) and abs(len_t2 - len_f2) > max(20, base_len * 0.02):
                mark(path, k, 'boolean-based', f'GET {path}?{k}=...: numeric true/false condition gives different page sizes ({len_t2} vs {len_f2} bytes)')

        # time-based: only tried when the parameter still looks worth it (error or boolean already hit, or value is numeric-ish)
        looks_promising = (path, k) in confirmed or re.fullmatch(r'\d+', str(params[i][1] or ''))
        if looks_promising:
            for label, payload, delay in TIME_PAYLOADS:
                r = client.fetch(_with(parts, params, i, (params[i][1] or '1') + payload))
                if r['error']:
                    continue
                if r['ms'] >= delay * 900 and r['ms'] - base_ms >= delay * 800:
                    # confirm once more to rule out a slow network blip
                    r2 = client.fetch(_with(parts, params, i, (params[i][1] or '1') + payload))
                    if r2['ms'] >= delay * 900:
                        mark(path, k, 'time-based', f'GET {path}?{k}=...{payload}  ->  {r["ms"]} ms and {r2["ms"]} ms (baseline {base_ms} ms)')
                        break

    for (path, param), row in confirmed.items():
        techniques = ', '.join(row['techniques'])
        rep.failed(f'SQL injection: {path} ({param})', Issue(
            title=f'SQL injection in parameter "{param}" of {path}', severity='Critical', area='web', asset=f'{path}?{param}', cwe='CWE-89',
            owasp='A05:2025 Injection', module='SQL injection tester',
            description=f'Parameter "{param}" of {path} shows {techniques} evidence of SQL injection. '
                        'This is an automated indication from response differences and timing; confirm manually before treating it as certain, '
                        'especially a lone boolean-based result.',
            impact='An attacker can likely read, change or delete database data through this parameter, and on some databases run further commands.',
            remediation='Use parameterised queries / prepared statements for every database call built from user input. Never build SQL by string concatenation or formatting.',
            evidence='\n'.join(row['evidence'][:8])), techniques)
    if not confirmed:
        rep.passed('SQL injection tests', f'{len(cases)} parameter(s) tried across {len(targets)} page(s), no injection confirmed')
    return rep
