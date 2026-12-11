"""Execution Engine: runs the generated project's tests with pytest and parses the pass/fail result.

Runs in a background thread (the same pattern as the Browser Recorder) so the HTTP request returns
immediately; the UI polls for the run's status. Uses pytest's built-in --junitxml report (no extra
plugin needed) to get a structured pass/fail/skip breakdown per test.
"""
import logging
import subprocess
import threading
from xml.etree import ElementTree as ET

from django.db import close_old_connections, connection as db_connection
from django.utils import timezone

from . import scaffold
from .models import ExecutionResult, ExecutionRun

log = logging.getLogger(__name__)
RUNNERS = {}
TIMEOUT_SECONDS = 600


class ExecutionError(Exception):
    """A problem the user can act on."""


# Terminal panel presets — deliberately NOT a free-type shell (arbitrary command execution from a web form
# is a real security risk even on a local machine). Each preset is a fixed, known-safe command.
PRESET_COMMANDS = {
    'pytest': ('Run pytest', lambda py, report: [py, '-m', 'pytest', '.', f'--junitxml={report}']),
    'install': ('Install requirements.txt', lambda py, report: [py, '-m', 'pip', 'install', '-r', 'requirements.txt']),
    'playwright_install': ('Install Playwright browsers', lambda py, report: [py, '-m', 'playwright', 'install']),
    'pip_list': ('List installed packages', lambda py, report: [py, '-m', 'pip', 'list']),
}


def default_python_path(workspace):
    """The generated project's own venv, if the user created one, else 'python' from PATH."""
    project_dir = scaffold.project_dir(workspace)
    for rel in ('venv/Scripts/python.exe', 'venv/bin/python', '.venv/Scripts/python.exe', '.venv/bin/python'):
        candidate = project_dir / rel
        if candidate.exists():
            return str(candidate)
    return 'python'


class ExecutionRunner(threading.Thread):
    def __init__(self, run_id, python_path, project_dir, command='pytest'):
        super().__init__(daemon=True, name=f'automation-exec-{run_id}')
        self.run_id = run_id
        self.python_path = python_path
        self.project_dir = project_dir
        self.command = command

    def run(self):
        close_old_connections()
        try:
            self._run()
        except Exception:
            log.exception('Execution run %s failed', self.run_id)
            ExecutionRun.objects.filter(pk=self.run_id).update(
                status='error', error='Unexpected error — see server logs.', ended_at=timezone.now())
        finally:
            RUNNERS.pop(self.run_id, None)
            db_connection.close()

    def _run(self):
        report_path = self.project_dir / 'report.xml'
        _, build_argv = PRESET_COMMANDS.get(self.command, PRESET_COMMANDS['pytest'])
        argv = build_argv(self.python_path, report_path.name)
        try:
            proc = subprocess.run(argv, cwd=str(self.project_dir), capture_output=True, text=True,
                                  timeout=TIMEOUT_SECONDS)
        except FileNotFoundError:
            ExecutionRun.objects.filter(pk=self.run_id).update(
                status='error', error=f'"{self.python_path}" was not found. Create a venv in the project folder '
                                      'and install requirements.txt, or point this at a Python that has pytest.',
                ended_at=timezone.now())
            return
        except subprocess.TimeoutExpired:
            ExecutionRun.objects.filter(pk=self.run_id).update(
                status='error', error=f'The test run did not finish within {TIMEOUT_SECONDS} seconds.',
                ended_at=timezone.now())
            return
        output = ((proc.stdout or '') + '\n' + (proc.stderr or ''))[-10000:]
        passed = failed = skipped = 0
        if self.command == 'pytest' and report_path.exists():
            passed, failed, skipped = _parse_junit(self.run_id, report_path)
        elif self.command == 'pytest' and proc.returncode != 0:
            ExecutionRun.objects.filter(pk=self.run_id).update(
                status='error', error='pytest did not produce a report — see raw output.', output=output,
                ended_at=timezone.now())
            return
        ExecutionRun.objects.filter(pk=self.run_id).update(
            status='completed', output=output, passed=passed, failed=failed, skipped=skipped,
            ended_at=timezone.now())


def _parse_junit(run_id, report_path):
    tree = ET.parse(report_path)
    root = tree.getroot()
    suite = root if root.tag == 'testsuite' else root.find('testsuite')
    passed = failed = skipped = 0
    results = []
    for case in suite.findall('testcase'):
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        duration_ms = int(float(case.get('time', 0) or 0) * 1000)
        failure = case.find('failure')
        error = case.find('error')
        skip = case.find('skipped')
        if failure is not None or error is not None:
            node = failure if failure is not None else error
            outcome, message = 'failed', (node.get('message') or (node.text or ''))
            failed += 1
        elif skip is not None:
            outcome, message = 'skipped', skip.get('message', '')
            skipped += 1
        else:
            outcome, message = 'passed', ''
            passed += 1
        results.append(ExecutionResult(run_id=run_id, name=name, outcome=outcome,
                                        duration_ms=duration_ms, message=(message or '')[:2000]))
    ExecutionResult.objects.bulk_create(results)
    return passed, failed, skipped


def start_run(workspace, python_path, command='pytest'):
    project_dir = scaffold.project_dir(workspace)
    if not project_dir.exists():
        raise ExecutionError('Generate the project skeleton first (Architecture Builder).')
    if command not in PRESET_COMMANDS:
        raise ExecutionError(f'Unknown command "{command}".')
    run = ExecutionRun.objects.create(workspace=workspace, command=command, python_path=python_path, status='running')
    runner = ExecutionRunner(run.pk, python_path, project_dir, command=command)
    RUNNERS[run.pk] = runner
    runner.start()
    return run
