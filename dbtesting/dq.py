"""Data Quality rules: run one now or on its schedule, keep the history, e-mail when a rule starts failing."""
import datetime
import logging
import threading
import time

from django.db import close_old_connections, connection as db_connection
from django.utils import timezone

from . import brain
from .executor import QueryError, run_sql
from .guard import NotReadOnly, check_readonly
from .models import DqRule, DqRun

log = logging.getLogger(__name__)
SAMPLE_ROWS = 20
RUN_LIMIT = 500
KEEP_RUNS = 200


def next_run(rule, now=None):
    """When the rule is due next (None for manual rules)."""
    now = now or timezone.now()
    if rule.schedule == 'hourly':
        return now + datetime.timedelta(hours=1)
    if rule.schedule == 'daily':
        local = timezone.localtime(now)
        due = local.replace(hour=rule.run_at.hour, minute=rule.run_at.minute, second=0, microsecond=0)
        if due <= local:
            due += datetime.timedelta(days=1)
        return due
    return None


def _num(v):
    try:
        return float(str(v).replace(',', ''))
    except (TypeError, ValueError):
        return None


def evaluate(rule, result):
    """(status, violations) for an answer."""
    rows = result['rows']
    if rule.expect == 'has_rows':
        return ('pass', 0) if rows else ('fail', 1)
    if rule.expect == 'zero':
        try:
            value = float(rows[0][0]) if rows and rows[0] else 0
        except (TypeError, ValueError):
            return 'error', 0
        return ('pass', 0) if value == 0 else ('fail', int(abs(value)))
    if rule.expect == 'count':
        actual = _num(rows[0][0]) if rows and rows[0] else 0
        target = _num((rule.params or {}).get('value'))
        if actual is None or target is None:
            return 'error', 0
        ok = {'eq': actual == target, 'gt': actual > target, 'gte': actual >= target,
              'lt': actual < target, 'lte': actual <= target}.get((rule.params or {}).get('op', 'eq'), False)
        return ('pass', 0) if ok else ('fail', int(abs(actual - target)))
    return ('pass', 0) if not rows else ('fail', len(rows))


def run_rule(rule, trigger='manual', send=True):
    """Run the rule once, record it, and return the DqRun."""
    previous = rule.last_status
    started = time.time()
    run = DqRun(rule=rule, trigger=trigger)
    try:
        check_readonly(rule.sql)                       # a quality rule only ever looks, whatever the connection allows
        result = run_sql(rule.connection, rule.sql, limit=RUN_LIMIT, source='dq')
        run.status, run.violations = evaluate(rule, result)
        if run.status == 'error':
            run.error = 'The first value of the answer is not a number.'
        run.columns = result['columns']
        run.sample = result['rows'][:SAMPLE_ROWS]
        run.truncated = result['truncated']
        run.ms = result['ms']
    except (QueryError, NotReadOnly) as exc:
        run.status, run.error = 'error', str(exc)[:500]
        run.ms = int((time.time() - started) * 1000)
    run.save()
    now = timezone.now()
    rule.last_status, rule.last_run_at, rule.last_violations = run.status, now, run.violations
    rule.next_run_at = next_run(rule, now) if rule.enabled else None
    rule.save(update_fields=['last_status', 'last_run_at', 'last_violations', 'next_run_at'])
    stale = list(rule.runs.values_list('pk', flat=True)[KEEP_RUNS:])
    if stale:
        DqRun.objects.filter(pk__in=stale).delete()
    if send and run.status in ('fail', 'error') and previous not in ('fail', 'error'):
        notify(rule, run)
    return run


def notify(rule, run):
    """E-mail the people on the rule once when it starts failing. Never raises."""
    from apitesting.mail import MailError, send_mail, split_emails
    to, _ = split_emails(rule.notify_emails)
    if not to:
        return False
    detail = '\n'.join(brain.explain_run(rule, run))
    text = (f'Data Quality rule "{rule.name}" ({rule.get_severity_display()}) in project {rule.project.name} '
            f'{"failed" if run.status == "fail" else "could not run"}.\n\n{detail}\n\nDatabase: {rule.connection.name}\n')
    try:
        send_mail(to, f'[BaigNova] Data quality {run.status}: {rule.name}', text)
        return True
    except MailError:
        log.warning('Data quality e-mail for rule %s was not sent', rule.pk)
        return False


def tick(now=None):
    """Run every enabled rule whose time has come. Returns the runs made."""
    now = now or timezone.now()
    made = []
    for rule in DqRule.objects.filter(enabled=True, next_run_at__lte=now).exclude(schedule='manual') \
            .select_related('connection', 'project'):
        rule.next_run_at = next_run(rule, now)              # claim it first so a slow run is not started twice
        rule.save(update_fields=['next_run_at'])
        made.append(run_rule(rule, trigger='schedule'))
    return made


_started = False


def _loop():
    time.sleep(5)
    while True:
        try:
            close_old_connections()
            tick()
        except Exception:
            log.exception('Data quality scheduler tick failed')
        finally:
            db_connection.close()
        time.sleep(30)


def start_scheduler():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name='dq-scheduler').start()
