"""Object Repository: "Scan this page" — open a headed browser on a URL and collect candidate
elements using the ported studio_runner.collect module (PSW UI Test Studio architecture).

Reuses dbtesting.qm_session.PlaywrightDriver as-is to launch the browser (same reuse pattern
already established for the Browser Recorder) — this module only adds the one-shot scan loop +
storage; it does not touch dbtesting's own code. Runs in a background thread so the HTTP
request returns immediately; the UI polls for the session's status.
"""
import logging
import threading

from django.db import close_old_connections, connection as db_connection
from django.utils import timezone

from dbtesting.qm_session import PlaywrightDriver, QmError, playwright_available

from .models import ScanFinding, ScanSession
from .studio_runner import collect

log = logging.getLogger(__name__)
RUNNERS = {}


class ScanRunner(threading.Thread):
    def __init__(self, session_id, driver, url):
        super().__init__(daemon=True, name=f'automation-scan-{session_id}')
        self.session_id = session_id
        self.driver = driver
        self.url = url

    def run(self):
        close_old_connections()
        try:
            self._run()
        except Exception as exc:
            if isinstance(exc, QmError):
                log.warning('Scan session %s could not run: %s', self.session_id, exc)
            else:
                log.exception('Scan session %s failed', self.session_id)
            message = str(exc) if isinstance(exc, QmError) else f'{type(exc).__name__}: {str(exc)[:300]}'
            ScanSession.objects.filter(pk=self.session_id).update(status='error', error=message[:500], ended_at=timezone.now())
        finally:
            RUNNERS.pop(self.session_id, None)
            try:
                self.driver.close()
            except Exception:
                pass
            db_connection.close()

    def _run(self):
        ScanSession.objects.filter(pk=self.session_id).update(status='running')
        self.driver.start(self.url, lambda *a, **k: None)
        try:
            self.driver.page.wait_for_load_state('networkidle', timeout=6000)
        except Exception:  # noqa: BLE001
            pass
        drafts = collect.scan_page(self.driver.page)
        ScanFinding.objects.bulk_create([
            ScanFinding(session_id=self.session_id, name=d['name'], type=d['type'], confidence=d['confidence'],
                       locators=d['locators'], fingerprint=d['fingerprint'], box=d.get('box') or {},
                       snippet=d.get('snippet', ''))
            for d in drafts
        ])
        ScanSession.objects.filter(pk=self.session_id).update(status='completed', ended_at=timezone.now())


def start_scan(workspace, user, page_name, url):
    if not playwright_available():
        raise QmError('Playwright is not installed on the server. Run: pip install playwright.')
    session = ScanSession.objects.create(workspace=workspace, page_name=page_name, url=url,
                                         created_by=user, status='starting')
    driver = PlaywrightDriver(headless=False, use_profile=False)
    runner = ScanRunner(session.pk, driver, url)
    RUNNERS[session.pk] = runner
    runner.start()
    return session


def save_findings(session, selected_ids, name_overrides=None):
    """Turn the session's selected ScanFinding rows into real RepoPage/RepoElement/RepoLocator rows.

    `name_overrides`: optional {finding_id: new_name} — the user may rename an element on the
    review screen before saving it (PSW UI Test Studio lets you fix the auto-picked name there).
    """
    from .models import RepoElement, RepoLocator, RepoPage

    name_overrides = name_overrides or {}
    page, _ = RepoPage.objects.get_or_create(workspace=session.workspace, name=session.page_name,
                                             defaults={'url': session.url})
    if page.url != session.url:
        page.url = session.url
        page.save(update_fields=['url'])
    created = 0
    for finding in session.findings.filter(pk__in=selected_ids):
        name = (name_overrides.get(finding.pk) or finding.name).strip()[:120] or finding.name
        element, _ = RepoElement.objects.update_or_create(
            page=page, name=name,
            defaults={'type': finding.type, 'confidence': finding.confidence,
                     'fingerprint': finding.fingerprint, 'snippet': finding.snippet, 'box': finding.box})
        element.locators.all().delete()
        RepoLocator.objects.bulk_create([
            RepoLocator(element=element, order=i + 1, strategy=l['strategy'], value=l['value'],
                       match_count=l.get('match_count', 0))
            for i, l in enumerate(finding.locators)
        ])
        created += 1
    return page, created
