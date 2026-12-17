import datetime
import json

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apitesting.mail import split_emails
from projects.models import Project

from . import brain, dq, validations
from .guard import NotReadOnly, check_readonly
from .models import DbConnection, DqRule, DqRun
from .views import _pick_project
from .views_studio import _body

MAX_PARAM_VALUES = 50


def run_json(run, rule=None, with_sample=True):
    d = {'id': run.pk, 'status': run.status, 'violations': run.violations, 'truncated': run.truncated,
         'error': run.error, 'ms': run.ms, 'trigger': run.trigger,
         'at': timezone.localtime(run.created_at).strftime('%d %b %H:%M')}
    if with_sample:
        d.update(columns=run.columns, sample=run.sample)
    return d


def clean_params(data):
    out = {}
    for k, v in (data.items() if isinstance(data, dict) else []):
        key = str(k)[:40]
        out[key] = [str(x)[:300] for x in v][:MAX_PARAM_VALUES] if isinstance(v, list) else str(v)[:2000]
    return out


def rule_json(r):
    last = r.runs.first()
    return {'id': r.pk, 'name': r.name, 'description': r.description, 'sql': r.sql, 'connection': r.connection_id,
            'kind': r.kind, 'params': r.params,
            'database': r.connection.name, 'expect': r.expect, 'severity': r.severity, 'schedule': r.schedule,
            'run_at': r.run_at.strftime('%H:%M'), 'enabled': r.enabled, 'notify_emails': r.notify_emails,
            'last_status': r.last_status, 'last_violations': r.last_violations,
            'last_run_at': timezone.localtime(r.last_run_at).strftime('%d %b %H:%M') if r.last_run_at else '',
            'next_run_at': timezone.localtime(r.next_run_at).strftime('%d %b %H:%M') if r.next_run_at else '',
            'last': run_json(last) if last else None,
            'explain': brain.explain_run(r, last) if last else [],
            'history': [run_json(x, with_sample=False) for x in r.runs.all()[:30]]}


@login_required
def quality_home(request):
    project, projects = _pick_project(request)
    return render(request, 'dbtesting/quality.html', {'project': project, 'projects': projects})


@login_required
def quality_data(request):
    project, _ = _pick_project(request)
    if project is None:
        return JsonResponse({'ok': False, 'error': 'No project.'}, status=404)
    return JsonResponse({
        'ok': True, 'project': {'id': project.pk, 'name': project.name},
        'connections': [{'id': c.pk, 'name': c.name} for c in project.db_connections.all()],
        'rules': [rule_json(r) for r in project.dq_rules.select_related('connection')],
        'suggestions': brain.suggestions(project), 'profile': brain.profile(project),
        'expect': [{'key': k, 'label': v} for k, v in DqRule.EXPECT],
        'severity': [{'key': k, 'label': v} for k, v in DqRule.SEVERITY],
        'schedule': [{'key': k, 'label': v} for k, v in DqRule.SCHEDULE],
        'categories': validations.CATEGORIES,
    })


@login_required
@require_POST
def quality_preview(request):
    """{ok, sql, error} - the SQL a declarative rule type would run, for a live read-only preview as the tester
    fills in its fields. Never runs anything; building the SQL text is all this does."""
    data = _body(request)
    conn = DbConnection.objects.filter(pk=data.get('connection') or 0).first()
    kind = str(data.get('kind') or '')
    if conn is None or kind not in validations.CATEGORY_KEYS:
        return JsonResponse({'ok': False, 'error': ''})
    sql, error = validations.build_sql(conn.db_type, kind, clean_params(data.get('params')))
    return JsonResponse({'ok': sql is not None, 'sql': sql or '', 'error': error or ''})


@login_required
@require_POST
def quality_save(request):
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    conn = DbConnection.objects.filter(pk=data.get('connection') or 0, project=project).first()
    name = str(data.get('name', '')).strip()[:200]
    if conn is None or not name:
        return JsonResponse({'ok': False, 'error': 'Give the rule a name and a database.'}, status=400)
    kind = str(data.get('kind') or 'sql')
    params = {}
    if kind == 'sql':
        sql = str(data.get('sql', '')).strip()
        if not sql:
            return JsonResponse({'ok': False, 'error': 'Write the query that finds bad data.'}, status=400)
    elif kind in validations.CATEGORY_KEYS:
        params = clean_params(data.get('params'))
        sql, error = validations.build_sql(conn.db_type, kind, params)
        if error:
            return JsonResponse({'ok': False, 'error': error}, status=400)
    else:
        return JsonResponse({'ok': False, 'error': 'Unknown rule type.'}, status=400)
    try:
        check_readonly(sql)
    except NotReadOnly as exc:
        return JsonResponse({'ok': False, 'error': f'A quality query must be a SELECT: {exc}'}, status=400)
    emails = str(data.get('notify_emails', '')).strip()
    if emails and split_emails(emails)[1]:
        return JsonResponse({'ok': False, 'error': 'One of the e-mail addresses is not valid.'}, status=400)
    rule = DqRule.objects.filter(pk=data.get('id') or 0, project=project).first()
    if DqRule.objects.filter(project=project, name=name).exclude(pk=rule.pk if rule else 0).exists():
        return JsonResponse({'ok': False, 'error': f'A rule named "{name}" already exists.'}, status=400)
    created = rule is None
    rule = rule or DqRule(project=project, created_by=request.user)
    rule.connection, rule.name, rule.sql, rule.kind, rule.params = conn, name, sql, kind, params
    rule.description = str(data.get('description', ''))[:2000]
    pick = lambda value, choices, default: value if value in dict(choices) else default
    rule.expect = 'count' if kind == 'count' else ('no_rows' if kind != 'sql' else
                 pick(data.get('expect'), DqRule.EXPECT, 'no_rows'))
    rule.severity = pick(data.get('severity'), DqRule.SEVERITY, 'medium')
    rule.schedule = pick(data.get('schedule'), DqRule.SCHEDULE, 'daily')
    try:
        h, m = str(data.get('run_at') or '06:00').split(':')[:2]
        rule.run_at = datetime.time(int(h) % 24, int(m) % 60)
    except ValueError:
        rule.run_at = datetime.time(6, 0)
    rule.enabled = bool(data.get('enabled', True))
    rule.notify_emails = emails
    if created:
        rule.source_key = str(data.get('source_key', ''))[:200]
    rule.next_run_at = dq.next_run(rule) if rule.enabled else None
    rule.save()
    return JsonResponse({'ok': True, 'rule': rule_json(rule)})


@login_required
@require_POST
def quality_delete(request, rule_id):
    get_object_or_404(DqRule, pk=rule_id).delete()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def quality_run(request, rule_id):
    rule = get_object_or_404(DqRule.objects.select_related('connection', 'project'), pk=rule_id)
    dq.run_rule(rule, trigger='manual')
    return JsonResponse({'ok': True, 'rule': rule_json(DqRule.objects.select_related('connection').get(pk=rule.pk))})
