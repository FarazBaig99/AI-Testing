"""Runs a built-in scanner and turns what it found into findings (without duplicates)."""
from django.db import connection
from django.utils import timezone

from . import rules
from .models import SecEvidence, SecFinding, SecFindingHistory, SecScan
from .scanners import code, ports, sqli, web
from .scanners.base import Report

SOURCE = 'Built-in scanner'


def execute(scan, password='', should_stop=lambda: False):
    p = scan.params
    if scan.kind == 'web':
        return web.scan(scan.location, p.get('username', ''), password, p.get('login_url', ''), bool(p.get('active')), int(p.get('max_pages') or 15),
                        not p.get('insecure'), should_stop)
    if scan.kind == 'ports':
        return ports.scan(scan.location, ports.parse_ports(p.get('ports', '')), should_stop=should_stop)
    if scan.kind == 'source':
        rep = Report()
        code.scan_secrets(scan.location, rep, should_stop)
        code.scan_code(scan.location, rep, should_stop)
        code.scan_dependencies(scan.location, rep, bool(p.get('online')))
        return rep
    if scan.kind == 'sqli':
        return sqli.scan(scan.location, p.get('username', ''), password, p.get('login_url', ''), int(p.get('max_pages') or 40),
                         not p.get('insecure'), should_stop)
    raise ValueError(f'Unknown scanner {scan.kind}')


def ingest(scan, issues, user=None):
    """Create a finding per new issue. A finding that already exists is not duplicated; a Fixed/Closed one that shows up again is reopened."""
    created = known = 0
    for it in issues:
        row = SecFinding.objects.filter(project=scan.project, title=it.title[:300], asset=it.asset[:500], source=SOURCE).first()
        if row:
            known += 1
            if row.status in rules.RESOLVED:
                old = row.status
                row.status, row.reason = 'Reopened', f'Found again by scan #{scan.pk}.'
                row.save(update_fields=['status', 'reason', 'updated_at'])
                SecFindingHistory.objects.create(finding=row, action='Reopened by scan', old=old, new='Reopened', note=f'Scan #{scan.pk} found it again.', by=user)
            continue
        f = SecFinding(project=scan.project, title=it.title[:300], area=it.area, environment=scan.target.environment if scan.target else 'QA', asset=it.asset[:500],
                       target=scan.target, owasp=it.owasp, cwe=it.cwe, severity=it.severity, module=it.module, description=it.description, impact=it.impact,
                       remediation=it.remediation, source=SOURCE, status='New', reported_by=user, scan=scan)
        f.due_date = f.default_due()
        f.recalculate()
        f.save()
        SecFindingHistory.objects.create(finding=f, action='Created by scanner', new='New', note=f'{scan.kind_name} #{scan.pk}', by=user)
        if it.evidence:
            clean, removed = rules.redact(it.evidence)
            SecEvidence.objects.create(finding=f, kind='Scanner output', title=f'{scan.kind_name} #{scan.pk}', content=clean, redactions=removed, added_by=user)
        created += 1
    return created, known


def run_scan(scan_id, password=''):
    scan = SecScan.objects.select_related('project', 'target').get(pk=scan_id)

    def stop():
        return SecScan.objects.filter(pk=scan_id, stop_requested=True).exists()

    try:
        rep = execute(scan, password, stop)
        created, known = ingest(scan, rep.issues, scan.started_by)
    except Exception as e:      # noqa: BLE001 - report it on the scan instead of dying silently in a thread
        SecScan.objects.filter(pk=scan_id).update(status='Failed', message=f'{type(e).__name__}: {e}'[:300], finished_at=timezone.now())
        return
    stopped = stop()
    ran = [c for c in rep.checks if c['result'] in ('pass', 'fail')]
    msg = 'Stopped before every check was done.' if stopped else ('' if ran else 'No check could run: see the list below.')
    SecScan.objects.filter(pk=scan_id).update(status='Stopped' if stopped else ('Failed' if not ran else 'Completed'), message=msg, checks=rep.checks,
                                              issues=len(rep.issues), created_findings=created, known_findings=known, finished_at=timezone.now())


def launch(scan_id, password=''):
    import threading

    def target():
        try:
            run_scan(scan_id, password)
        finally:
            connection.close()
    t = threading.Thread(target=target, daemon=True)
    THREADS[scan_id] = t
    t.start()


THREADS = {}


def refresh_stale():
    for s in SecScan.objects.filter(status='Running'):
        t = THREADS.get(s.pk)
        if not t or not t.is_alive():
            s.status, s.message, s.finished_at = 'Interrupted', 'The server restarted while this scan was running.', timezone.now()
            s.save(update_fields=['status', 'message', 'finished_at'])
