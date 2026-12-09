"""A Query Manager session: a separate Chrome/Edge window (Playwright) is opened on the application URL while one
database poller per watched database records the SQL behind the user's actions. The tester logs in to the application
themselves in that window; no application credentials ever pass through BaigNova. Everything runs in one background
thread inside the server, because Playwright's sync API must stay in the thread that started it."""
import logging
import os
import threading
import time
from urllib.parse import urlsplit

from django.db import close_old_connections, connection as db_connection
from django.utils import timezone

from . import qm_adapters
from .models import QmEvent, QmSession

log = logging.getLogger(__name__)
RUNNERS = {}                   # session id -> SessionRunner
PUMP_MS = 250

# Playwright's sync API marks this thread as having a "running" asyncio loop in between its own calls (its own
# bookkeeping for nested calls - see wait_for_future() in playwright/_impl/_greenlets.py), which is not a real
# async context. Without this, Django's ORM would refuse every database save from a session's background thread
# with SynchronousOnlyOperation. This is Django's own documented escape hatch for exactly this false positive -
# nothing in this app runs ORM calls from a genuine async view, so disabling the check costs nothing here.
os.environ.setdefault('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')


class QmError(Exception):
    """A problem the tester can act on."""


def playwright_available():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


# Chrome's own network error codes, translated into something a tester can act on. This is never a BaigNova bug:
# the browser genuinely could not reach the address, usually because of VPN / network / certificate trust.
NET_ERRORS = [
    ('ERR_CONNECTION_TIMED_OUT', 'the connection timed out'),
    ('ERR_NAME_NOT_RESOLVED', 'the address could not be resolved (DNS) - check it is typed correctly'),
    ('ERR_CONNECTION_REFUSED', 'the connection was refused - the application may be down, or a firewall is blocking it'),
    ('ERR_CONNECTION_RESET', 'the connection was reset partway through'),
    ('ERR_PROXY_CONNECTION_FAILED', 'the configured proxy could not be reached'),
    ('ERR_TUNNEL_CONNECTION_FAILED', 'the configured proxy could not be reached'),
    ('ERR_SSL_PROTOCOL_ERROR', 'a TLS/SSL error occurred while connecting'),
    ('ERR_CERT_', "the site's certificate was rejected"),
    ('ERR_NETWORK_CHANGED', 'the network changed while connecting'),
    ('ERR_INTERNET_DISCONNECTED', 'this computer has no internet/network connection right now'),
]


def _goto_error(exc, url):
    """A clear sentence for a Page.goto failure, or None when it is not a recognised network error."""
    text = str(exc)
    host = urlsplit(url).hostname or url
    for code, why in NET_ERRORS:
        if code in text:
            return (f'Could not reach "{host}": {why}. This is a network problem, not a BaigNova one: check you are '
                    f'connected to the VPN / network this address needs, and that {url} opens in your own browser '
                    'right now. If it does open there but not here, a corporate VPN helper tied only to your regular '
                    'browser profile may be the reason.')
    if 'Timeout' in text and 'exceeded' in text:
        return f'"{url}" did not finish loading in time. The site (or the VPN to reach it) may be slow right now; try again.'
    return None


def safe_url(url):
    """Path plus the names of the query parameters (values can hold tokens, so they are dropped)."""
    parts = urlsplit(url or '')
    names = [p.split('=')[0] for p in (parts.query or '').split('&') if p]
    return (parts.path or '/') + ('?' + '&'.join(n + '=*' for n in names[:8]) if names else '')


# What the page tells us about the user's actions. Typed values are never sent, only which field changed.
INIT_SCRIPT = r"""
(() => {
  if (window.__qmInstalled) return; window.__qmInstalled = true;
  const clean = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 70);
  const nameOf = el => {
    if (!el) return '';
    const lab = el.id && document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
    return clean(el.getAttribute('aria-label') || (lab && lab.innerText) || el.placeholder || el.name || el.id ||
                 (el.type === 'password' ? '' : el.value) || el.innerText || el.title || el.tagName);
  };
  const send = p => { try { window.__qmEvent(p); } catch (e) {} };
  document.addEventListener('click', e => {
    const t = e.target.closest ? (e.target.closest('button, a, [role=button], [role=tab], [role=menuitem], input[type=submit], input[type=button], li, tr, td') || e.target) : e.target;
    send({action: 'click', target: nameOf(t), tag: (t.tagName || '').toLowerCase(), page: location.pathname});
  }, true);
  document.addEventListener('change', e => {
    const t = e.target; send({action: 'change', target: nameOf(t), tag: (t.tagName || '').toLowerCase(), page: location.pathname});
  }, true);
  document.addEventListener('submit', e => send({action: 'submit', target: nameOf(e.target), tag: 'form', page: location.pathname}), true);
})();
"""


def default_chrome_profile():
    """The Chrome profile this computer's user already browses with (cookies, logins, extensions, any corporate
    access helper). Windows only for now. None when it cannot be found."""
    base = os.environ.get('LOCALAPPDATA')
    if not base:
        return None
    path = os.path.join(base, 'Google', 'Chrome', 'User Data')
    return path if os.path.isdir(path) else None


def _profile_locked(user_data_dir):
    """True while Chrome itself is already running on this profile (its own lock file is held)."""
    lock = os.path.join(user_data_dir, 'lockfile') if os.name != 'nt' else os.path.join(user_data_dir, 'SingletonLock')
    return os.path.exists(lock)


CDP_PORT = 9222


def cdp_ready():
    """True when the user's own Chrome is already running with remote debugging turned on (started with
    --remote-debugging-port). A session can then share that very window - no closing Chrome, no profile lock."""
    try:
        import urllib.request
        with urllib.request.urlopen(f'http://127.0.0.1:{CDP_PORT}/json/version', timeout=1):
            return True
    except Exception:
        return False


def _find_chrome_exe():
    for env, sub in (('PROGRAMFILES', r'Google\Chrome\Application\chrome.exe'),
                     ('PROGRAMFILES(X86)', r'Google\Chrome\Application\chrome.exe'),
                     ('LOCALAPPDATA', r'Google\Chrome\Application\chrome.exe')):
        base = os.environ.get(env)
        path = os.path.join(base, sub) if base else None
        if path and os.path.isfile(path):
            return path
    return None


def launch_chrome_with_debugging():
    """Starts the user's own Chrome once with remote debugging turned on, so every Query Manager session after this
    can share that running Chrome (cdp_ready() becomes True) instead of needing it closed each time. Chrome must be
    fully closed for this one-time step - two Chrome windows cannot share one profile."""
    profile = default_chrome_profile()
    if not profile:
        raise QmError('Could not find your Chrome profile on this computer (only Windows is supported for this option).')
    if _profile_locked(profile):
        raise QmError('Chrome is still open. Close every Chrome window once, then try this again - after this one time '
                      'you will not need to close Chrome for the Query Manager again.')
    chrome_exe = _find_chrome_exe()
    if not chrome_exe:
        raise QmError('Could not find chrome.exe on this computer.')
    import subprocess
    subprocess.Popen([chrome_exe, f'--remote-debugging-port={CDP_PORT}', f'--user-data-dir={profile}'],
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)


class PlaywrightDriver:
    """Drives Chrome/Edge installed on this machine; no browser download is needed."""

    def __init__(self, headless=False, use_profile=False):
        self.headless = headless
        self.use_profile = use_profile
        self.attached = False          # True when sharing an already-running Chrome via CDP (close() must not kill it)
        self.pw = self.browser = self.context = self.page = None
        self.started = {}

    def start(self, url, emit):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise QmError('Playwright is not installed on the server. Run: pip install playwright '
                          '(it uses the Chrome or Edge already on this computer).')
        profile = None
        attach_cdp = False
        if self.use_profile:
            attach_cdp = cdp_ready()
            if not attach_cdp:
                profile = default_chrome_profile()
                if not profile:
                    raise QmError('Could not find your Chrome profile on this computer (only Windows is supported for this option).')
                if _profile_locked(profile):
                    raise QmError('Your own Chrome is open without sharing turned on, so a new window cannot reuse it. '
                                  'Either close every Chrome window and start the session again, or click "Enable Chrome '
                                  'sharing" once (below) so Chrome never needs closing again.')
        self.pw = sync_playwright().start()
        if attach_cdp:
            try:
                self.browser = self.pw.chromium.connect_over_cdp(f'http://127.0.0.1:{CDP_PORT}')
            except Exception as exc:
                raise QmError('Could not attach to your already-running Chrome: ' + str(exc)[:300]) from exc
            self.context = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context(no_viewport=True)
            self.attached = True
        elif self.use_profile:
            try:
                self.context = self.pw.chromium.launch_persistent_context(
                    profile, channel='chrome', headless=self.headless, no_viewport=not self.headless)
            except Exception as exc:
                raise QmError('Could not open your Chrome profile: ' + str(exc)[:300]) from exc
            self.browser = self.context.browser
        else:
            last = None
            for channel in ('chrome', 'msedge'):
                try:
                    self.browser = self.pw.chromium.launch(channel=channel, headless=self.headless)
                    break
                except Exception as exc:
                    last = exc
            if self.browser is None:
                raise QmError('Chrome or Edge could not be started: ' + str(last)[:200])
            self.context = self.browser.new_context(no_viewport=not self.headless)
        context = self.context
        context.expose_function('__qmEvent', lambda p: emit('ui', {k: str(v)[:100] for k, v in (p or {}).items()}))
        context.add_init_script(INIT_SCRIPT)
        self.page = context.new_page()
        self.page.on('request', self._on_request)
        self.page.on('response', lambda r: self._on_response(r, emit))
        self.page.on('framenavigated', lambda f: emit('ui', {'action': 'open page', 'target': safe_url(f.url), 'tag': 'page',
                                                             'page': safe_url(f.url)}) if f == self.page.main_frame else None)
        try:
            self.page.goto(url, wait_until='domcontentloaded', timeout=45000)
        except Exception as exc:
            raise QmError(_goto_error(exc, url) or f'Could not open "{url}": {str(exc)[:300]}') from exc

    def _on_request(self, request):
        if request.resource_type in ('xhr', 'fetch'):
            self.started[id(request)] = time.time()

    def _on_response(self, response, emit):
        request = response.request
        began = self.started.pop(id(request), None)
        if began is None:
            return
        emit('api', {'method': request.method, 'url': safe_url(request.url), 'status': response.status,
                     'ms': int((time.time() - began) * 1000)})

    def pump(self, ms):
        self.page.wait_for_timeout(ms)

    def alive(self):
        try:
            if self.page.is_closed():
                return False
            return self.browser.is_connected() if self.browser is not None else bool(self.context.pages)
        except Exception:
            return False

    def close(self):
        if self.attached:
            # Sharing the user's already-running Chrome: close only the tab we opened, never the browser itself.
            for thing, method in ((self.page, 'close'), (self.pw, 'stop')):
                try:
                    if thing is not None:
                        getattr(thing, method)()
                except Exception:
                    pass
            return
        # browser is None for a persistent context (launch_persistent_context); closing the context is enough.
        for thing, method in ((self.browser, 'close'), (self.context if self.use_profile else None, 'close'), (self.pw, 'stop')):
            try:
                if thing is not None:
                    getattr(thing, method)()
            except Exception:
                pass


class SessionRunner(threading.Thread):
    def __init__(self, session_id, driver, pollers):
        super().__init__(daemon=True, name=f'qm-session-{session_id}')
        self.session_id = session_id
        self.driver = driver
        self.pollers = list(pollers)
        self.stop_flag = threading.Event()
        self.buffer = []

    def stop(self):
        self.stop_flag.set()

    def emit(self, kind, data):
        self.buffer.append((timezone.now(), kind, data))

    def flush(self):
        if self.buffer:
            batch, self.buffer = self.buffer, []
            QmEvent.objects.bulk_create([QmEvent(session_id=self.session_id, at=at, kind=k, data=d) for at, k, d in batch])

    def _set(self, **fields):
        QmSession.objects.filter(pk=self.session_id).update(**fields)

    def run(self):
        close_old_connections()
        try:
            self._run()
        except Exception as exc:
            if isinstance(exc, QmError):
                log.warning('Query Manager session %s could not run: %s', self.session_id, exc)
            else:
                log.exception('Query Manager session %s failed', self.session_id)
            message = str(exc) if isinstance(exc, QmError) else f'{type(exc).__name__}: {str(exc)[:300]}'
            self.emit('info', {'text': message})
            self._finish('error', message)
        finally:
            RUNNERS.pop(self.session_id, None)
            db_connection.close()

    def _finish(self, status, error=''):
        try:
            self.flush()
        except Exception:
            log.exception('Could not save the last Query Manager events')
        self.driver.close()
        for poller in self.pollers:
            poller.close()
        self._set(status=status, error=error[:500], ended_at=timezone.now())

    def _run(self):
        session = QmSession.objects.get(pk=self.session_id)
        ready, problems = [], []
        for poller in self.pollers:
            try:
                poller.connect()
                poller.prime()
                ready.append(poller)
            except Exception as exc:
                problems.append(qm_adapters.describe_failure(poller.c, exc))
                poller.close()
        for text, fix in problems:                  # with All databases the others are still watched
            self.emit('info', {'text': text, 'fix': fix})
        if not ready and not problems:
            raise QmError('There is no database to watch.')
        self.pollers = ready
        self.driver.start(session.app_url, self.emit)
        if ready:
            self.emit('info', {'text': 'Watching ' + ', '.join(p.c.name for p in ready) + '. Log in to the application in '
                                       'the browser window and use it as normal.'})
        else:       # the browser half still works: UI actions and API calls are recorded, SQL is not
            self.emit('info', {'text': 'Browser only: no database can be read yet, so UI actions and API calls are '
                                       'recorded but not the SQL behind them. Fix the grant above, then start a new session.'})
        self._set(status='running')
        last_poll = 0.0
        while not self.stop_flag.is_set() and self.driver.alive():
            self.driver.pump(PUMP_MS)
            if time.time() - last_poll >= qm_adapters.POLL_SECONDS:
                last_poll = time.time()
                self._poll()
            self.flush()
        self._poll()
        self._finish('stopped')

    def _poll(self):
        for poller in self.pollers:
            try:
                for event in poller.poll():
                    event['database'] = poller.c.name
                    self.emit('sql', event)
            except Exception as exc:
                if not poller.warned:
                    poller.warned = True
                    text, fix = qm_adapters.describe_failure(poller.c, exc)
                    self.emit('info', {'text': text, 'fix': fix})


def pollers_for(session):
    """One poller per watched database: the chosen one, or every supported database of the project."""
    if session.connection_id:
        connections = [session.connection]
    else:
        connections = list(session.project.db_connections.all())
    pollers = [p for p in (qm_adapters.poller_for(c) for c in connections) if p is not None]
    if not pollers:
        raise QmError('None of the databases can be watched yet: the Query Manager supports Oracle, PostgreSQL, '
                      'MySQL, MariaDB and SQL Server.')
    return pollers


def start_session(session, headless=False, use_profile=False, driver=None, pollers=None):
    """Create the runner for `session` and start it. Raises QmError when the pieces are missing."""
    pollers = pollers or pollers_for(session)
    if driver is None and not playwright_available():
        raise QmError('Playwright is not installed on the server. Run: pip install playwright '
                      '(it uses the Chrome or Edge already on this computer).')
    runner = SessionRunner(session.pk, driver or PlaywrightDriver(headless=headless, use_profile=use_profile), pollers)
    RUNNERS[session.pk] = runner
    runner.start()
    return runner


def stop_session(session_id):
    runner = RUNNERS.get(session_id)
    if runner:
        runner.stop()
        return True
    return False


def mark_orphans():
    """Sessions that say running but whose thread is gone (the server restarted) are closed."""
    live = set(RUNNERS)
    QmSession.objects.filter(status__in=('starting', 'running')).exclude(pk__in=live).update(
        status='stopped', error='The server restarted during this session.', ended_at=timezone.now())
