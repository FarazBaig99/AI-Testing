"""Source-code scanners that read a folder on the server: hard-coded secrets (what Gitleaks does), insecure code patterns
(a small Semgrep-style rule set) and vulnerable dependencies (looked up in OSV.dev, only when the user allows the internet lookup).

Secrets are never copied: findings show the file and line and a masked value (first characters only)."""
import json
import os
import re
import urllib.error
import urllib.request

from .base import Issue, Report

SKIP_DIRS = {'.git', 'node_modules', 'venv', '.venv', 'env', '__pycache__', 'dist', 'build', '.idea', '.vscode', 'site-packages', 'bower_components', 'tools'}
BINARY = {'.png', '.jpg', '.jpeg', '.gif', '.ico', '.pdf', '.zip', '.gz', '.tar', '.exe', '.dll', '.so', '.pyc', '.woff', '.woff2', '.ttf', '.mp4',
          '.mp3', '.sqlite3', '.db', '.min.js', '.map', '.lock', '.svg', '.xlsx', '.docx', '.jar', '.class', '.bin'}
MAX_FILE = 1_000_000
MAX_FILES = 20000
PLACEHOLDER = re.compile(r'(change[-_ ]?me|example|your[-_ ]|<[^>]+>|\$\{|\{\{|xxx+|dummy|sample|placeholder|os\.environ|getenv|process\.env|\*{3,}|password123|test)', re.I)

SECRETS = [
    ('AWS access key', re.compile(r'\b(AKIA|ASIA)[0-9A-Z]{16}\b'), 'Critical'),
    ('Private key', re.compile(r'-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY'), 'Critical'),
    ('GitHub token', re.compile(r'\bgh[pousr]_[A-Za-z0-9]{36,}\b'), 'Critical'),
    ('Slack token', re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}\b'), 'High'),
    ('Google API key', re.compile(r'\bAIza[0-9A-Za-z_\-]{35}\b'), 'High'),
    ('Stripe live key', re.compile(r'\bsk_live_[0-9a-zA-Z]{24,}\b'), 'Critical'),
    ('JSON Web Token', re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b'), 'Medium'),
    ('Password in connection string', re.compile(r'\b[a-z][a-z0-9+.-]*://[^\s:/@\'"]+:([^\s@\'"]{4,})@[^\s\'"]+'), 'High'),
    ('Hard-coded password or key', re.compile(r'(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)\b\s*[:=]\s*[\'"]([^\'"\s]{8,})[\'"]'), 'High'),
]

# ext group -> [(title, regex, severity, cwe, advice)]
RULES = {
    'py': [
        ('Use of eval()', r'(?<![\w.])eval\(', 'High', 'CWE-95', 'Never evaluate text as code. Use ast.literal_eval or a parser.'),
        ('Use of exec()', r'(?<![\w.])exec\(', 'High', 'CWE-95', 'Never execute text as code.'),
        ('Unsafe deserialisation (pickle)', r'\bpickle\.loads?\(', 'Medium', 'CWE-502', 'Do not unpickle untrusted data. Use JSON.'),
        ('Unsafe yaml.load', r'\byaml\.load\((?![^)]*Loader\s*=\s*(?:yaml\.)?Safe)', 'Medium', 'CWE-502', 'Use yaml.safe_load.'),
        ('Shell command with shell=True', r'subprocess\.\w+\([^)]*shell\s*=\s*True', 'High', 'CWE-78', 'Pass a list of arguments and leave shell off.'),
        ('os.system call', r'\bos\.system\(', 'Medium', 'CWE-78', 'Use subprocess with a list of arguments.'),
        ('Weak hash (MD5 / SHA-1)', r'\bhashlib\.(?:md5|sha1)\(', 'Low', 'CWE-327', 'Use SHA-256 or better; use a password hasher for passwords.'),
        ('TLS verification disabled', r'verify\s*=\s*False', 'Medium', 'CWE-295', 'Leave certificate verification on.'),
        ('SQL built with string formatting', r'\.execute\(\s*(?:f["\']|["\'][^"\']*["\']\s*(?:%|\+|\.format))', 'High', 'CWE-89', 'Use parameterised queries.'),
        ('Debug mode on', r'^\s*DEBUG\s*=\s*True', 'Medium', 'CWE-489', 'Turn DEBUG off in production.'),
        ('All hosts allowed', r'ALLOWED_HOSTS\s*=\s*\[\s*[\'"]\*[\'"]', 'Medium', 'CWE-16', 'List the real host names.'),
        ('Hard-coded Django SECRET_KEY', r'^\s*SECRET_KEY\s*=\s*[\'"]', 'Medium', 'CWE-798', 'Read the key from the environment.'),
        ('mark_safe on dynamic content', r'\bmark_safe\(', 'Low', 'CWE-79', 'Make sure the content is escaped first.'),
        ('CSRF protection disabled', r'@csrf_exempt', 'Low', 'CWE-352', 'Keep CSRF protection on unless the endpoint is a token-authenticated API.'),
    ],
    'js': [
        ('Use of eval()', r'(?<![\w.])eval\(', 'High', 'CWE-95', 'Do not evaluate strings as code.'),
        ('innerHTML assignment', r'\.innerHTML\s*=', 'Medium', 'CWE-79', 'Use textContent, or sanitise the HTML.'),
        ('document.write', r'document\.write\(', 'Medium', 'CWE-79', 'Build DOM nodes instead.'),
        ('React dangerouslySetInnerHTML', r'dangerouslySetInnerHTML', 'Medium', 'CWE-79', 'Sanitise the HTML first.'),
        ('Command execution (child_process)', r'child_process[^\n]*\bexec\(|\bexec\(\s*[`\'"][^`\'"]*\$\{', 'High', 'CWE-78', 'Use execFile with an argument list.'),
        ('TLS verification disabled', r'rejectUnauthorized\s*:\s*false', 'Medium', 'CWE-295', 'Leave certificate verification on.'),
    ],
    'php': [
        ('Use of eval()', r'\beval\s*\(', 'High', 'CWE-95', 'Do not evaluate strings as code.'),
        ('SQL query with request data', r'(?:mysql_query|mysqli_query|->query)\([^;]*\$_(?:GET|POST|REQUEST)', 'High', 'CWE-89', 'Use prepared statements.'),
        ('File include from request data', r'\b(?:include|require)(?:_once)?\s*\(?\s*\$_(?:GET|POST|REQUEST)', 'High', 'CWE-98', 'Never build include paths from input.'),
        ('Unserialize of request data', r'\bunserialize\(\s*\$_(?:GET|POST|REQUEST|COOKIE)', 'High', 'CWE-502', 'Use JSON.'),
        ('Weak hash (MD5 / SHA-1)', r'\b(?:md5|sha1)\(', 'Low', 'CWE-327', 'Use password_hash for passwords, SHA-256 otherwise.'),
    ],
    'java': [
        ('Command execution', r'Runtime\.getRuntime\(\)\.exec\(', 'Medium', 'CWE-78', 'Avoid shell commands; validate arguments strictly.'),
        ('SQL built by concatenation', r'(?:executeQuery|executeUpdate|prepareStatement)\(\s*"[^"]*"\s*\+', 'High', 'CWE-89', 'Use PreparedStatement parameters.'),
        ('Weak hash (MD5 / SHA-1)', r'MessageDigest\.getInstance\("(?:MD5|SHA-?1)"\)', 'Low', 'CWE-327', 'Use SHA-256 or better.'),
        ('Trust-all certificate manager', r'X509TrustManager|TrustAllCerts', 'Medium', 'CWE-295', 'Use the default trust store.'),
    ],
    'cs': [
        ('SQL built by concatenation', r'new\s+SqlCommand\([^;]*\+', 'High', 'CWE-89', 'Use SqlParameter.'),
        ('Weak hash (MD5 / SHA-1)', r'(?:MD5|SHA1)\.Create\(\)', 'Low', 'CWE-327', 'Use SHA-256 or better.'),
    ],
}
EXT = {'.py': 'py', '.js': 'js', '.jsx': 'js', '.ts': 'js', '.tsx': 'js', '.php': 'php', '.java': 'java', '.cs': 'cs'}
COMPILED = {g: [(t, re.compile(p, re.M), s, c, a) for t, p, s, c, a in rows] for g, rows in RULES.items()}


def walk(root):
    n = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.')]
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in BINARY or f.endswith('.min.js'):
                continue
            p = os.path.join(dirpath, f)
            try:
                if os.path.getsize(p) > MAX_FILE:
                    continue
            except OSError:
                continue
            n += 1
            if n > MAX_FILES:
                return
            yield p


def read(path):
    try:
        with open(path, 'rb') as fh:
            raw = fh.read()
    except OSError:
        return None
    if b'\0' in raw[:2000]:
        return None
    return raw.decode('utf-8', 'replace')


def mask(value):
    return (value[:3] + '*' * 6) if len(value) > 6 else '******'


def scan_secrets(root, rep, should_stop=lambda: False):
    found, files = {}, 0
    for path in walk(root):
        if should_stop():
            break
        text = read(path)
        if text is None:
            continue
        files += 1
        rel = os.path.relpath(path, root)
        for name, rx, sev in SECRETS:
            for m in rx.finditer(text):
                value = m.group(m.lastindex or 0)
                if PLACEHOLDER.search(m.group(0)):
                    continue
                line = text.count('\n', 0, m.start()) + 1
                found.setdefault((name, sev), []).append(f'{rel}:{line}  value starts {mask(value)}')
    if not files:
        rep.not_run('Secrets scan', 'no readable file was found in the folder')
        return
    rep.info('Secrets scan: files read', str(files))
    if not found:
        rep.passed('Hard-coded secrets', f'{files} file(s) read, none found')
    for (name, sev), where in found.items():
        rep.failed(f'Secret: {name}', Issue(
            title=f'Hard-coded secret: {name}', severity=sev, area='code', asset=root, cwe='CWE-798', owasp='A07 Identification and Authentication Failures', module='Secrets scan',
            description=f'{len(where)} place(s) in the code contain what looks like a {name.lower()}. The values are not copied here, only their location.',
            impact='Anyone who can read the code (or its history) can use the secret.',
            remediation='Rotate the secret now, remove it from the code and its history, and load it from the environment or a vault.', evidence='\n'.join(where[:25])), f'{len(where)} place(s)')


def scan_code(root, rep, should_stop=lambda: False):
    found, files = {}, 0
    for path in walk(root):
        if should_stop():
            break
        group = EXT.get(os.path.splitext(path)[1].lower())
        if not group:
            continue
        text = read(path)
        if text is None:
            continue
        files += 1
        rel = os.path.relpath(path, root)
        low = rel.lower().replace('\\', '/')
        if '/tests/' in '/' + low or os.path.basename(low).startswith('test'):
            continue
        for title, rx, sev, cwe, advice in COMPILED[group]:
            for m in rx.finditer(text):
                found.setdefault((title, sev, cwe, advice), []).append(f'{rel}:{text.count(chr(10), 0, m.start()) + 1}  {text[m.start():text.find(chr(10), m.start())][:90].strip()}')
    if not files:
        rep.not_run('Insecure code patterns', 'no Python, JavaScript, PHP, Java or C# file was found')
        return
    rep.info('Code scan: source files read', f'{files} (test files are skipped)')
    if not found:
        rep.passed('Insecure code patterns', 'none of the built-in rules matched')
    for (title, sev, cwe, advice), where in found.items():
        rep.failed(f'Code: {title}', Issue(
            title=f'Insecure code: {title}', severity=sev, area='code', asset=root, cwe=cwe, owasp='A03 Injection' if cwe in ('CWE-89', 'CWE-78', 'CWE-95', 'CWE-79') else 'A05 Security Misconfiguration',
            description=f'{len(where)} place(s) match this rule. A pattern match is a hint, not proof: read each place and decide whether it is really reachable with untrusted input.',
            remediation=advice, module='Code scan', evidence='\n'.join(where[:25])), f'{len(where)} place(s)')


# ------------------------------------------------------------------ dependencies
def parse_dependencies(root):
    deps = []
    for path in walk(root):
        name = os.path.basename(path).lower()
        rel = os.path.relpath(path, root)
        text = read(path)
        if text is None:
            continue
        if re.fullmatch(r'requirements[\w.-]*\.txt', name):
            for line in text.splitlines():
                m = re.match(r'^\s*([A-Za-z0-9_.-]+)\s*==\s*([A-Za-z0-9_.+-]+)', line)
                if m:
                    deps.append(('PyPI', m.group(1), m.group(2), rel))
        elif name == 'package.json':
            try:
                data = json.loads(text)
            except ValueError:
                continue
            for sect in ('dependencies', 'devDependencies'):
                for pkg, ver in (data.get(sect) or {}).items():
                    v = re.match(r'^[\^~=v]*(\d+\.\d+\.\d+)$', str(ver).strip())
                    if v:
                        deps.append(('npm', pkg, v.group(1), rel))
    return deps


def osv_lookup(deps):
    """OSV.dev: returns {index: [{'id', 'summary', 'severity', 'fixed'}]}. Sends only package names and versions."""
    def call(url, body=None):
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Content-Type': 'application/json', 'User-Agent': 'BaigNova-SecurityScanner/1.0'})
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode())
    out = {}
    res = call('https://api.osv.dev/v1/querybatch', {'queries': [{'package': {'name': n, 'ecosystem': e}, 'version': v} for e, n, v, _ in deps]})
    for i, item in enumerate(res.get('results', [])):
        ids = [v['id'] for v in item.get('vulns', [])][:8]
        rows = []
        for vid in ids:
            try:
                d = call(f'https://api.osv.dev/v1/vulns/{vid}')
            except (urllib.error.URLError, OSError, ValueError):
                d = {}
            sev = str((d.get('database_specific') or {}).get('severity', '')).upper()
            fixed = sorted({ev['fixed'] for a in d.get('affected', []) for r in a.get('ranges', []) for ev in r.get('events', []) if 'fixed' in ev})
            rows.append({'id': vid, 'summary': (d.get('summary') or '')[:200], 'severity': {'CRITICAL': 'Critical', 'HIGH': 'High', 'MODERATE': 'Medium', 'MEDIUM': 'Medium', 'LOW': 'Low'}.get(sev, 'Medium'), 'fixed': fixed[:4]})
        if rows:
            out[i] = rows
    return out


def scan_dependencies(root, rep, online=False, lookup=osv_lookup):
    deps = parse_dependencies(root)
    if not deps:
        rep.not_run('Vulnerable dependencies', 'no pinned dependency was found (requirements*.txt with ==, or package.json with exact versions)')
        return
    rep.info('Dependencies found', f'{len(deps)} pinned package(s) in ' + ', '.join(sorted({d[3] for d in deps}))[:200])
    if not online:
        rep.not_run('Vulnerable dependencies', 'A vulnerability database is needed. Tick "look up vulnerabilities on OSV.dev" to send the package names and versions (nothing else) to the free OSV.dev service.')
        return
    try:
        res = lookup(deps)
    except (urllib.error.URLError, OSError, ValueError) as e:
        rep.not_run('Vulnerable dependencies', f'the OSV.dev lookup failed: {e}')
        return
    if not res:
        rep.passed('Vulnerable dependencies', f'{len(deps)} package(s) checked against OSV.dev, no known vulnerability')
    order = ['Low', 'Medium', 'High', 'Critical']
    for i, vulns in res.items():
        eco, name, ver, rel = deps[i]
        sev = max((v['severity'] for v in vulns), key=order.index)
        fixed = sorted({f for v in vulns for f in v['fixed']})
        rep.failed(f'Dependency: {name} {ver}', Issue(
            title=f'Vulnerable dependency: {name} {ver}', severity=sev, area='code', asset=f'{rel} ({eco})', owasp='A06 Vulnerable and Outdated Components', module='Dependency scan',
            description=f'{name} {ver} has {len(vulns)} known vulnerability record(s) in OSV.dev: ' + '; '.join(f"{v['id']} {v['summary']}".strip() for v in vulns) + '.',
            impact='Known flaws of this exact version can be used against the application if the affected code is reachable.',
            remediation='Upgrade to a fixed version' + (f': {", ".join(fixed)}' if fixed else '.') + ' Check whether the vulnerable function is actually used.',
            evidence='\n'.join(f"{v['id']} ({v['severity']}) {v['summary']}" for v in vulns)), f'{len(vulns)} record(s)')
