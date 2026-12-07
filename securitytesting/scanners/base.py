"""Shared types of the built-in scanners.

A scanner returns a Report: the list of checks it really ran (pass / fail / not run, with the reason) and the issues it found.
Honest-data rule: a check that could not run is listed as "not run" with the reason, never as "pass"."""
from dataclasses import dataclass


@dataclass
class Issue:
    title: str
    severity: str
    area: str
    description: str
    remediation: str
    asset: str = ''
    owasp: str = ''
    cwe: str = ''
    impact: str = ''
    evidence: str = ''
    module: str = ''


class Report:
    def __init__(self):
        self.checks = []            # {'name', 'result': pass|fail|not run, 'detail'}
        self.issues = []
        self.notes = []

    def passed(self, name, detail=''):
        self.checks.append({'name': name, 'result': 'pass', 'detail': detail})

    def failed(self, name, issue, detail=''):
        self.checks.append({'name': name, 'result': 'fail', 'detail': detail})
        self.issues.append(issue)

    def not_run(self, name, why):
        self.checks.append({'name': name, 'result': 'not run', 'detail': why})

    def info(self, name, detail):
        """Something measured that is neither a pass nor a problem (e.g. the list of open ports)."""
        self.checks.append({'name': name, 'result': 'info', 'detail': detail})
