"""Browser Recorder: opens Chrome/Edge on the project's app and records the user's actions.

Reuses dbtesting.qm_session.PlaywrightDriver (built for the Query Manager) as-is — it already drives a real
Chrome/Edge window (no browser download), injects the click/change/submit capture script, and reports API
calls. This module only adds the recording loop + storage; it does not touch dbtesting's own code.
"""
import logging
import threading

from django.db import close_old_connections, connection as db_connection
from django.utils import timezone

from dbtesting.qm_session import PlaywrightDriver, QmError, cdp_ready, default_chrome_profile, playwright_available

from .models import RecordedAction, RecordedSession

log = logging.getLogger(__name__)
RUNNERS = {}
PUMP_MS = 250


class RecorderRunner(threading.Thread):
    def __init__(self, session_id, driver):
        super().__init__(daemon=True, name=f'automation-recorder-{session_id}')
        self.session_id = session_id
        self.driver = driver
        self.stop_flag = threading.Event()
        self.buffer = []
        self.seq = 0

    def stop(self):
        self.stop_flag.set()

    def emit(self, kind, data):
        self.seq += 1
        self.buffer.append((self.seq, timezone.now(), kind, data))

    def flush(self):
        if self.buffer:
            batch, self.buffer = self.buffer, []
            RecordedAction.objects.bulk_create(
                [RecordedAction(session_id=self.session_id, seq=seq, at=at, kind=kind, data=data)
                 for seq, at, kind, data in batch])

    def _set(self, **fields):
        RecordedSession.objects.filter(pk=self.session_id).update(**fields)

    def run(self):
        close_old_connections()
        try:
            self._run()
        except Exception as exc:
            if isinstance(exc, QmError):
                log.warning('Automation Recorder session %s could not run: %s', self.session_id, exc)
            else:
                log.exception('Automation Recorder session %s failed', self.session_id)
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
            log.exception('Could not save the last recorded actions')
        self.driver.close()
        self._set(status=status, error=error[:500], ended_at=timezone.now())

    def _run(self):
        session = RecordedSession.objects.get(pk=self.session_id)
        self.driver.start(session.app_url, self.emit)
        self.emit('info', {'text': 'Recording. Use the application in the opened browser window as normal.'})
        self._set(status='running')
        while not self.stop_flag.is_set() and self.driver.alive():
            self.driver.pump(PUMP_MS)
            self.flush()
        self._finish('stopped')


def start_recording(workspace, user, app_url, use_profile=False):
    if not playwright_available():
        raise QmError('Playwright is not installed on the server. Run: pip install playwright.')
    session = RecordedSession.objects.create(workspace=workspace, app_url=app_url, use_profile=use_profile,
                                              created_by=user, status='starting')
    driver = PlaywrightDriver(headless=False, use_profile=use_profile)
    runner = RecorderRunner(session.pk, driver)
    RUNNERS[session.pk] = runner
    runner.start()
    return session


def stop_recording(session_id):
    runner = RUNNERS.get(session_id)
    if runner:
        runner.stop()
        return True
    RecordedSession.objects.filter(pk=session_id, status__in=['starting', 'running']).update(
        status='stopped', ended_at=timezone.now())
    return False


def mark_orphans():
    live = set(RUNNERS)
    RecordedSession.objects.filter(status__in=('starting', 'running')).exclude(pk__in=live).update(
        status='stopped', error='The server restarted during this session.', ended_at=timezone.now())
