"""Object Repository: run a RepoTestCase using the ported Resolver (studio_runner.pom) against a
real, headed browser — steps reference elements by NAME, resolved through their saved locators
with automatic fallback. Same background-thread pattern as the Browser Recorder / Execution Engine.
"""
import logging
import threading
import time

from django.db import close_old_connections, connection as db_connection
from django.utils import timezone

from dbtesting.qm_session import PlaywrightDriver, QmError, playwright_available

from .models import RepoRun, RepoStepResult
from .studio_runner.pom.registry import ElementDef, LocatorDef, PageDef, Registry
from .studio_runner.pom.resolver import ElementNotFound, Resolver

log = logging.getLogger(__name__)
RUNNERS = {}


def _build_registry(workspace):
    reg = Registry()
    for page in workspace.repo_pages.all():
        reg.pages[page.pk] = PageDef(page.pk, page.name, page.url)
        for el in page.elements.all():
            locs = tuple(LocatorDef(l.strategy, l.value) for l in el.active_locators)
            reg.elements[el.pk] = ElementDef(el.pk, el.name, page.name, el.type, locs)
    return reg


class RepoRunRunner(threading.Thread):
    def __init__(self, run_id, driver, start_url, steps, registry):
        super().__init__(daemon=True, name=f'automation-repo-run-{run_id}')
        self.run_id = run_id
        self.driver = driver
        self.start_url = start_url
        self.steps = steps
        self.registry = registry

    def run(self):
        close_old_connections()
        try:
            self._run()
        except Exception as exc:
            log.exception('Repository run %s failed', self.run_id)
            RepoRun.objects.filter(pk=self.run_id).update(status='error', error=str(exc)[:500], ended_at=timezone.now())
        finally:
            RUNNERS.pop(self.run_id, None)
            try:
                self.driver.close()
            except Exception:
                pass
            db_connection.close()

    def _run(self):
        # Playwright's sync API is thread-bound: the browser must be launched in THIS thread,
        # not the request thread that created the driver object (start_run only constructs it).
        self.driver.start(self.start_url, lambda *a, **k: None)
        page = self.driver.page
        resolver = Resolver(page)
        for step in self.steps:
            started = time.time()
            status, locator_used, fallback_used, error = 'pass', '', False, ''
            try:
                if step.action == 'goto':
                    url = self.registry.page(step.page_id).url
                    page.goto(url, wait_until='domcontentloaded', timeout=30000)
                else:
                    el = self.registry.element(step.element_id)
                    resolved = resolver.resolve(el)
                    locator_used, fallback_used = resolved.description, resolved.fallback
                    loc = resolved.locator
                    if step.action == 'click':
                        loc.click(timeout=5000)
                    elif step.action == 'fill':
                        loc.fill(step.value, timeout=5000)
                    elif step.action == 'select':
                        loc.select_option(step.value, timeout=5000)
                    elif step.action == 'check':
                        loc.check(timeout=5000)
                    elif step.action == 'uncheck':
                        loc.uncheck(timeout=5000)
                    elif step.action == 'assert_visible':
                        if not loc.is_visible():
                            raise AssertionError('Element is not visible.')
                    elif step.action == 'assert_text':
                        actual = (loc.text_content(timeout=5000) or '').strip()
                        if actual != step.value.strip():
                            raise AssertionError(f'Expected "{step.value}", got "{actual}".')
            except ElementNotFound as exc:
                status, error = 'fail', str(exc)[:500]
            except Exception as exc:  # noqa: BLE001
                status, error = 'fail', str(exc)[:500]
            RepoStepResult.objects.create(
                run_id=self.run_id, order=step.order, description=step.describe(),
                status=status, locator_used=locator_used, fallback_used=fallback_used,
                error=error, duration_ms=int((time.time() - started) * 1000))
            if status != 'pass':
                break
        RepoRun.objects.filter(pk=self.run_id).update(status='completed', ended_at=timezone.now())


def start_run(workspace, testcase):
    if not playwright_available():
        raise QmError('Playwright is not installed on the server. Run: pip install playwright.')
    steps = list(testcase.steps.select_related('page', 'element', 'element__page').all())
    if not steps:
        raise QmError('This test case has no steps yet.')
    first_goto = next((s for s in steps if s.action == 'goto' and s.page), None)
    start_url = first_goto.page.url if first_goto else (steps[0].element.page.url if steps[0].element else '')
    if not start_url:
        raise QmError('Add a "Go to page" step first.')
    run = RepoRun.objects.create(workspace=workspace, testcase=testcase, status='running')
    registry = _build_registry(workspace)
    driver = PlaywrightDriver(headless=False, use_profile=False)
    runner = RepoRunRunner(run.pk, driver, start_url, steps, registry)
    RUNNERS[run.pk] = runner
    runner.start()
    return run
