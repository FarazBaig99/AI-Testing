import json
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apitesting.models import Environment
from dbtesting.views import _pick_project
from projects.models import Project

from . import execution, loadcfg, metrics, quicktest, runner, scenarios
from .models import PerfPlan, PerfRun, PerfScenario, PerfSubject, PerfTarget, PerfTargetHistory, PerfWorkload

MAX_USERS = 1_000_000


# ------------------------------------------------------------------ helpers
def _project_or_404(request):
    return get_object_or_404(Project, pk=request.POST.get('project') or 0)


def _environment(project, raw):
    return Environment.objects.filter(project=project, pk=raw).first() if raw else None


def _number(raw, label, minimum=None, maximum=None, integer=False):
    """(value, error) of a number typed in a form."""
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None, f'{label} must be a number.'
    if value != value.to_integral_value() and integer:
        return None, f'{label} must be a whole number.'
    if minimum is not None and value < minimum:
        return None, f'{label} must be at least {minimum}.'
    if maximum is not None and value > maximum:
        return None, f'{label} must be at most {maximum}.'
    return value, ''


def _page_context(request):
    project, projects = _pick_project(request)
    return {'project': project, 'projects': projects}


def _history(target, action, user):
    PerfTargetHistory.objects.create(target=target, version=target.version, action=action, snapshot=target.snapshot(), by=user)


# ------------------------------------------------------------------ dashboard
def readiness(project):
    """The lifecycle of a performance test (define requirements -> ... -> compare baseline) with what is really done.
    state: done | todo | later (a step whose tooling is not built yet is never shown as done)."""
    targets = project.perf_targets
    workloads = project.perf_workloads
    approved = targets.filter(status='Approved').count()
    steps = [
        ('Define performance requirements', 'done' if approved else 'todo',
         f'{approved} approved target(s)' if approved else 'Add targets and approve them (Targets & SLAs).'),
        ('Select project and environment', 'done' if project.api_environments.exists() else 'todo',
         'Environments exist for this project.' if project.api_environments.exists() else 'Add an environment in API Testing.'),
        ('Design workload model', 'done' if workloads.exists() else 'todo',
         f'{workloads.count()} workload model(s)' if workloads.exists() else 'Create one (Workload Models).'),
        ('Build performance scenarios', 'done' if project.perf_scenarios.exists() else 'todo',
         f'{project.perf_scenarios.count()} scenario(s)' if project.perf_scenarios.exists() else 'Pick the APIs, workflows and database queries to test (Scenarios).'),
        ('Configure monitoring', 'later', 'Application, database and infrastructure monitoring: later phase.'),
        ('Validate test setup', 'later', 'Needs the execution engine.'),
        ('Execute performance test', 'later', 'Needs the execution engine (k6 integration, next phase).'),
        ('Analyse results', 'later', 'Needs results from executions.'),
        ('Identify and track defects', 'later', 'Links to Defect Management once runs exist.'),
        ('Compare baseline and approve', 'later', 'Needs at least one approved run.'),
    ]
    return steps


KPIS = [
    ('Total test runs', 'runs'), ('Passed / failed vs SLA', 'sla'), ('Average response time', 'avg_ms'),
    ('P90 / P95 / P99', 'percentiles'), ('Throughput', 'throughput_rps'), ('Concurrent users', 'users'),
    ('Error rate', 'error_rate_pct'), ('Peak CPU', 'cpu_pct'), ('Peak memory', 'memory_pct'),
    ('Database latency', 'db_ms'), ('SLA compliance', 'compliance'), ('Regression vs baseline', 'regression'),
]


def kpi_values(project, run):
    """[{label, key, value}] where value is None ("Not available") for everything that was not measured.
    Only the latest finished run is used; CPU, memory, database time and regression need monitoring / a baseline."""
    total = project.perf_runs.exclude(status__in=['queued', 'running', 'failed']).count()
    values = {'runs': str(total) if total else None}
    if run is not None:
        o = run.overall
        v = verdicts(run)
        passed, failed = sum(1 for x in v if x['ok'] is True), sum(1 for x in v if x['ok'] is False)
        judged = passed + failed
        fmt = lambda x, unit: None if x is None else f'{x} {unit}'.strip()
        values.update({
            'sla': f'{passed} passed / {failed} failed' if judged else None,
            'avg_ms': fmt(o.get('avg_ms'), 'ms'),
            'percentiles': ' / '.join(str(o[k]) for k in ('p90_ms', 'p95_ms', 'p99_ms')) + ' ms' if all(o.get(k) is not None for k in ('p90_ms', 'p95_ms', 'p99_ms')) else None,
            'throughput_rps': fmt(o.get('throughput_rps'), 'req/s'),
            'users': str(run.peak_users) if run.peak_users else None,
            'error_rate_pct': fmt(o.get('error_rate_pct'), '%'),
            'compliance': f'{round(100 * passed / judged)} %' if judged else None,
        })
    return [{'label': label, 'key': key, 'value': values.get(key)} for label, key in KPIS]


@login_required
def dashboard(request):
    ctx = _page_context(request)
    project = ctx['project']
    if project is not None:
        ctx.update({
            'steps': readiness(project),
            'targets_total': project.perf_targets.count(),
            'targets_approved': project.perf_targets.filter(status='Approved').count(),
            'workloads_total': project.perf_workloads.count(),
        })
        latest = project.perf_runs.filter(status__in=['finished', 'stopped']).first()
        latest = latest if latest and latest.overall.get('samples') else None
        ctx.update({'kpis': kpi_values(project, latest), 'has_runs': latest is not None, 'latest': latest,
                    'runs_total': project.perf_runs.exclude(status__in=['queued', 'failed']).count()})
    ctx['tab'] = 'dashboard'
    return render(request, 'perftesting/dashboard.html', ctx)


# ------------------------------------------------------------------ targets (SLA / SLO)
def clean_target(post, project):
    """(fields, error) for a target form."""
    level, scope, metric = post.get('level', ''), post.get('scope', ''), post.get('metric', '')
    if level not in metrics.LEVELS:
        return None, 'Choose SLA or SLO.'
    if scope not in metrics.SCOPES:
        return None, 'Choose what the target applies to.'
    if metric not in metrics.METRICS:
        return None, 'Choose what to measure.'
    endpoint = post.get('endpoint', '').strip()[:300]
    if scope != 'Project' and not endpoint:
        return None, 'Name the API or endpoint this target is for (for example POST /api/v1/gha).'
    if scope == 'Project':
        endpoint = ''
    value, error = _number(post.get('value'), 'The target value', minimum=Decimal('0.001'), maximum=metrics.METRICS[metric][3])
    if error:
        return None, error
    return {'level': level, 'scope': scope, 'endpoint': endpoint, 'metric': metric,
            'operator': metrics.METRICS[metric][2], 'value': value, 'note': post.get('note', '').strip()[:500],
            'environment': _environment(project, post.get('environment'))}, ''


@login_required
def targets(request):
    ctx = _page_context(request)
    project = ctx['project']
    if project is not None:
        ctx.update({
            'targets': list(project.perf_targets.select_related('environment', 'approved_by').prefetch_related('history__by')),
            'environments': list(project.api_environments.all()),
            'metrics': [(k, v[0], v[1]) for k, v in metrics.METRICS.items()],
            'levels': metrics.LEVELS, 'scopes': metrics.SCOPES,
            'catalog': scenarios.catalog(project), 'kinds': scenarios.KINDS,
            'subjects': list(project.perf_subjects.all()),
            'load_fields': loadcfg.FIELDS,
        })
    ctx['tab'] = 'targets'
    return render(request, 'perftesting/targets.html', ctx)


@login_required
@require_POST
def target_save(request):
    project = _project_or_404(request)
    fields, error = clean_target(request.POST, project)
    back = redirect(f"{reverse('perf_targets')}?project={project.pk}")
    if error:
        messages.error(request, error)
        return back
    target = PerfTarget.objects.filter(pk=request.POST.get('id') or 0, project=project).first()
    with transaction.atomic():
        if target is None:
            target = PerfTarget.objects.create(project=project, created_by=request.user, **fields)
            _history(target, 'created', request.user)
            messages.success(request, 'Target added as a draft. Approve it when the business has agreed.')
        else:
            before = target.snapshot()
            for key, value in fields.items():
                setattr(target, key, value)
            if target.snapshot() == before:
                messages.info(request, 'Nothing changed.')
                return back
            if target.status == 'Approved':                  # an approved target is never changed silently
                target.status, target.version = 'Draft', target.version + 1
                target.approved_by, target.approved_at = None, None
                messages.warning(request, f'Saved as version {target.version}. It is a draft again and needs approval.')
            else:
                messages.success(request, 'Target updated.')
            target.save()
            _history(target, 'edited', request.user)
    return back


@login_required
@require_POST
def target_approve(request, target_id):
    target = get_object_or_404(PerfTarget, pk=target_id)
    if target.status != 'Approved':
        target.status, target.approved_by, target.approved_at = 'Approved', request.user, timezone.now()
        target.save()
        _history(target, 'approved', request.user)
        messages.success(request, f'{target.label} target approved (version {target.version}).')
    return redirect(f"{reverse('perf_targets')}?project={target.project_id}")


@login_required
@require_POST
def target_delete(request, target_id):
    target = get_object_or_404(PerfTarget, pk=target_id)
    project_id = target.project_id
    target.delete()
    messages.success(request, 'Target deleted.')
    return redirect(f"{reverse('perf_targets')}?project={project_id}")


# ------------------------------------------------------------------ workload models
def clean_workload(post, project):
    """(fields, error) for a workload form. The traffic mix must add up to 100%."""
    name = post.get('name', '').strip()[:150]
    if not name:
        return None, 'Give the workload model a name.'
    model_type = post.get('model_type', '')
    if model_type not in dict(metrics.MODEL_TYPES):
        return None, 'Choose concurrent users or arrival rate.'
    pattern = post.get('pattern', '')
    if pattern not in dict(metrics.PATTERNS):
        return None, 'Choose a load pattern.'
    out = {'name': name, 'description': post.get('description', '').strip()[:500], 'model_type': model_type,
           'pattern': pattern, 'environment': _environment(project, post.get('environment')), 'users': None, 'arrival_rps': None}
    if model_type == 'concurrent':
        users, error = _number(post.get('users'), 'Virtual users', 1, MAX_USERS, integer=True)
        out['users'] = int(users) if not error else None
    else:
        rate, error = _number(post.get('arrival_rps'), 'Arrival rate', Decimal('0.1'), 1_000_000)
        out['arrival_rps'] = rate if not error else None
    if error:
        return None, error
    for field, label, low in (('ramp_up_min', 'Ramp-up', 0), ('steady_min', 'Steady duration', 1), ('ramp_down_min', 'Ramp-down', 0)):
        value, error = _number(post.get(field), label + ' (minutes)', low, 24 * 60, integer=True)
        if error:
            return None, error
        out[field] = int(value)
    think_min, error = _number(post.get('think_min_s'), 'Minimum think time', 0, 600)
    if error:
        return None, error
    think_max, error = _number(post.get('think_max_s'), 'Maximum think time', 0, 600)
    if error:
        return None, error
    if think_min > think_max:
        return None, 'Minimum think time cannot be more than the maximum.'
    out['think_min_s'], out['think_max_s'] = think_min, think_max
    pacing = post.get('pacing_s', '').strip()
    if pacing:
        pacing, error = _number(pacing, 'Pacing', 0, 3600)
        if error:
            return None, error
    out['pacing_s'] = pacing or None

    names, percents, transactions = post.getlist('mix_name'), post.getlist('mix_percent'), post.getlist('mix_transaction')
    mix, total = [], Decimal(0)
    for i, raw_name in enumerate(names):
        if not raw_name.strip() and not (percents[i:i + 1] and percents[i].strip()):
            continue                                                   # an empty row is ignored
        if not raw_name.strip():
            return None, 'Every row of the traffic mix needs a name (for example "Search GHA").'
        percent, error = _number(percents[i] if i < len(percents) else '', f'Share of "{raw_name.strip()}"', Decimal('0.1'), 100)
        if error:
            return None, error
        total += percent
        mix.append({'name': raw_name.strip()[:100], 'percent': float(percent),
                    'transaction': (transactions[i] if i < len(transactions) else '').strip()[:300]})
    if not mix:
        return None, 'Add at least one user activity to the traffic mix.'
    if abs(total - 100) > Decimal('0.01'):
        return None, f'The traffic mix adds up to {total}%. It must add up to exactly 100%.'
    out['mix'] = mix
    return out, ''


@login_required
def workloads(request):
    ctx = _page_context(request)
    project = ctx['project']
    if project is not None:
        ctx.update({'workloads': list(project.perf_workloads.select_related('environment')),
                    'environments': list(project.api_environments.all()),
                    'patterns': metrics.PATTERNS, 'model_types': metrics.MODEL_TYPES})
    ctx['tab'] = 'workloads'
    return render(request, 'perftesting/workloads.html', ctx)


@login_required
@require_POST
def workload_save(request):
    project = _project_or_404(request)
    fields, error = clean_workload(request.POST, project)
    back = redirect(f"{reverse('perf_workloads')}?project={project.pk}")
    if error:
        messages.error(request, error)
        return back
    workload = PerfWorkload.objects.filter(pk=request.POST.get('id') or 0, project=project).first()
    clash = PerfWorkload.objects.filter(project=project, name=fields['name']).exclude(pk=workload.pk if workload else 0)
    if clash.exists():
        messages.error(request, f'A workload model named "{fields["name"]}" already exists.')
        return back
    if workload is None:
        PerfWorkload.objects.create(project=project, created_by=request.user, **fields)
        messages.success(request, 'Workload model created.')
    else:
        for key, value in fields.items():
            setattr(workload, key, value)
        workload.version += 1
        workload.save()
        messages.success(request, f'Workload model updated (version {workload.version}).')
    return back


@login_required
@require_POST
def workload_delete(request, workload_id):
    workload = get_object_or_404(PerfWorkload, pk=workload_id)
    project_id = workload.project_id
    workload.delete()
    messages.success(request, 'Workload model deleted.')
    return redirect(f"{reverse('perf_workloads')}?project={project_id}")


# ------------------------------------------------------------------ scenarios (APIs, workflows, DB queries to test)
@login_required
def scenario_list(request):
    ctx = _page_context(request)
    project = ctx['project']
    if project is not None:
        cat = scenarios.catalog(project)
        ctx.update({
            'catalog': cat, 'kinds': scenarios.KINDS,
            'catalog_counts': [(label, len(cat[key])) for key, label in scenarios.KINDS],
            'scenarios': [{'obj': s, 'items': scenarios.resolve(project, s.items)} for s in project.perf_scenarios.select_related('workload')],
            'workloads': list(project.perf_workloads.all()),
        })
    ctx['tab'] = 'scenarios'
    return render(request, 'perftesting/scenarios.html', ctx)


@login_required
@require_POST
def scenario_save(request):
    project = _project_or_404(request)
    back = redirect(f"{reverse('perf_scenarios')}?project={project.pk}")
    name = request.POST.get('name', '').strip()[:150]
    if not name:
        messages.error(request, 'Give the scenario a name.')
        return back
    items, error = scenarios.clean_items(request.POST, project)
    if error:
        messages.error(request, error)
        return back
    scenario = PerfScenario.objects.filter(pk=request.POST.get('id') or 0, project=project).first()
    if PerfScenario.objects.filter(project=project, name=name).exclude(pk=scenario.pk if scenario else 0).exists():
        messages.error(request, f'A scenario named "{name}" already exists.')
        return back
    fields = {'name': name, 'description': request.POST.get('description', '').strip()[:500], 'items': items,
              'workload': project.perf_workloads.filter(pk=request.POST.get('workload') or 0).first()}
    if scenario is None:
        PerfScenario.objects.create(project=project, created_by=request.user, **fields)
        messages.success(request, 'Scenario created.')
    else:
        for key, value in fields.items():
            setattr(scenario, key, value)
        scenario.version += 1
        scenario.save()
        messages.success(request, f'Scenario updated (version {scenario.version}).')
    return back


@login_required
@require_POST
def scenario_delete(request, scenario_id):
    scenario = get_object_or_404(PerfScenario, pk=scenario_id)
    project_id = scenario.project_id
    scenario.delete()
    messages.success(request, 'Scenario deleted.')
    return redirect(f"{reverse('perf_scenarios')}?project={project_id}")


# ------------------------------------------------------------------ subjects: APIs / collections / queries fetched from the other modules
@login_required
@require_POST
def subject_get(request):
    """Fetch the picked APIs, collections, workflows or queries. Their data is copied here and set up automatically."""
    project = _project_or_404(request)
    back = redirect(f"{reverse('perf_targets')}?project={project.pk}")
    added = already = 0
    for pick in request.POST.getlist('pick'):
        kind, _, ref = pick.partition(':')
        if kind not in dict(PerfSubject.KINDS):
            continue
        found = scenarios.fetch(project, kind, ref)
        if found is None:
            continue
        name, data = found
        _, created = PerfSubject.objects.update_or_create(project=project, kind=kind, ref_id=int(ref),
                                                          defaults={'name': name[:600], 'data': data, 'added_by': request.user})
        added, already = added + created, already + (not created)
    if not (added or already):
        messages.error(request, 'Nothing was selected.')
    else:
        messages.success(request, f'{added} fetched' + (f', {already} refreshed with the latest data' if already else '') + '.')
    return back


@login_required
@require_POST
def subject_delete(request, subject_id):
    subject = get_object_or_404(PerfSubject, pk=subject_id)
    project_id = subject.project_id
    subject.delete()
    messages.success(request, 'Removed from performance testing.')
    return redirect(f"{reverse('perf_targets')}?project={project_id}")


@login_required
@require_POST
def subject_load(request, subject_id):
    """Save the load settings (threads, ramp-up, loops, ...) of one fetched API / collection / query."""
    subject = get_object_or_404(PerfSubject, pk=subject_id)
    cfg, error = loadcfg.clean(request.POST)
    if error:
        messages.error(request, error)
    else:
        subject.load = cfg
        subject.save(update_fields=['load'])
        messages.success(request, f'Load settings saved for {subject.name}.' if cfg else f'Load settings cleared for {subject.name}.')
    return redirect(f"{reverse('perf_targets')}?project={subject.project_id}")


@login_required
@require_POST
def subject_run(request, subject_id):
    """Run a fetched API / collection / workflow with its Load settings (k6, in its own process)."""
    subject = get_object_or_404(PerfSubject, pk=subject_id)
    project = subject.project
    back = redirect(f"{reverse('perf_targets')}?project={project.pk}")
    if subject.kind not in execution.EXECUTABLE:
        messages.error(request, 'Only APIs, collections and workflows can be run here. Database queries are not load tested yet.')
    elif not subject.load:
        messages.error(request, 'Set the Load settings first: how many users, and loops or a duration.')
    elif not request.POST.get('permission'):
        messages.error(request, 'Tick the box to confirm you are allowed to put load on this system.')
    elif any(_refresh(r).active for r in project.perf_runs.filter(status__in=['queued', 'running'])):
        messages.error(request, 'Another test of this project is still running. Wait for it to finish or stop it.')
    else:
        calls, problems, notes = execution.plan_calls(project, subject.kind, subject.ref_id)
        if problems:
            messages.error(request, 'Cannot run this: ' + ' '.join(problems[:5]))
            return back
        load = subject.load
        run = PerfRun.objects.create(
            project=project, plan_name=subject.name[:150], kind='api', url=calls[0]['url'], method=calls[0]['method'],
            stages=[{'users': load['threads'], 'seconds': execution.planned_seconds(load, len(calls))}],
            think_seconds=load.get('think_time_s', 0), calls=calls, load=load, notes=notes, created_by=request.user)
        ok, message = runner.start(run)
        if not ok:
            run.status, run.error, run.finished_at = 'failed', message, timezone.now()
            run.save(update_fields=['status', 'error', 'finished_at'])
            messages.error(request, message)
        return redirect('perf_run', run_id=run.pk)
    return back


# ------------------------------------------------------------------ guided test (URL + type of test + steps)
@login_required
def quick(request):
    ctx = _page_context(request)
    project = ctx['project']
    if project is not None:
        ctx['plans'] = list(project.perf_plans.all())
    ctx.update({'tab': 'quick', 'kinds': quicktest.KINDS, 'methods': quicktest.METHODS})
    return render(request, 'perftesting/quick.html', ctx)


@login_required
def quick_stages(request):
    """The steps worked out from the numbers typed (one place for the rule; the page asks here)."""
    def number(name):
        try:
            return int(float(request.GET.get(name) or 0))
        except ValueError:
            return 0
    try:
        stages = quicktest.generate(request.GET.get('kind', ''), number('max_users'), number('steps'), number('seconds'), number('normal_users') or None)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)})
    return JsonResponse({'stages': stages, 'totals': quicktest.totals(stages)})


@login_required
@require_POST
def quick_save(request):
    project = _project_or_404(request)
    back = redirect(f"{reverse('perf_quick')}?project={project.pk}")
    name = request.POST.get('name', '').strip()[:150]
    url, error = quicktest.clean_url(request.POST.get('url'))
    method = request.POST.get('method', 'GET')
    kind = request.POST.get('kind', '')
    stages, stage_error = quicktest.clean_stages(request.POST.getlist('stage_users'), request.POST.getlist('stage_seconds'))
    think, think_error = quicktest.clean_think(request.POST.get('think_seconds'))
    if not name:
        error = 'Give the test a name.'
    elif kind not in quicktest.KIND_NAMES:
        error = 'Choose a type of test.'
    elif method not in quicktest.METHODS:
        error = 'Choose GET, POST, PUT, PATCH or DELETE.'
    elif not error and stage_error:
        error = stage_error
    elif not error and think_error:
        error = think_error
    elif not error and not request.POST.get('permission'):
        error = 'Tick the box to confirm you are allowed to put load on this URL.'
    if error:
        messages.error(request, error)
        return back
    plan = PerfPlan.objects.filter(pk=request.POST.get('id') or 0, project=project).first()
    fields = {'name': name, 'url': url, 'method': method, 'kind': kind, 'stages': stages, 'think_seconds': think,
              'note': request.POST.get('note', '').strip()[:500], 'permission_confirmed': True}
    if plan is None:
        PerfPlan.objects.create(project=project, created_by=request.user, **fields)
        messages.success(request, 'Test plan saved. It has not been run yet.')
    else:
        for key, value in fields.items():
            setattr(plan, key, value)
        plan.version += 1
        plan.save()
        messages.success(request, f'Test plan updated (version {plan.version}). It has not been run yet.')
    return back


@login_required
@require_POST
def quick_delete(request, plan_id):
    plan = get_object_or_404(PerfPlan, pk=plan_id)
    project_id = plan.project_id
    plan.delete()
    messages.success(request, 'Test plan deleted.')
    return redirect(f"{reverse('perf_quick')}?project={project_id}")


# ------------------------------------------------------------------ runs (k6) and their results
STALE_AFTER = 90


def _refresh(run):
    """A run whose process vanished must not stay 'running' forever."""
    if not run.active:
        return run
    age = (timezone.now() - (run.started_at or run.created_at)).total_seconds()
    if run.status == 'queued' and age > STALE_AFTER:
        run.status, run.error, run.finished_at = 'failed', 'The test did not start. Is k6 installed and the server able to start processes?', timezone.now()
        run.save(update_fields=['status', 'error', 'finished_at'])
    elif run.status == 'running' and not runner.is_alive(run.k6_pid) and age > run.planned_seconds + STALE_AFTER:
        run.status, run.error, run.finished_at = 'failed', 'The test process stopped unexpectedly.', timezone.now()
        run.save(update_fields=['status', 'error', 'finished_at'])
    return run


def verdicts(run):
    """Each approved target that applies to this run, with what was measured. ok is None when it was not measured:
    that is shown as Not evaluated, never as Passed."""
    from urllib.parse import urlsplit
    path = urlsplit(run.url).path or '/'
    peak = {'users': run.peak_users}
    out = []
    for t in run.project.perf_targets.filter(status='Approved').select_related('environment'):
        if t.scope == 'Endpoint' and t.endpoint.strip() != f'{run.method} {path}':
            continue
        if t.scope == 'API':
            continue                                                   # API / collection targets belong to API runs
        measured = run.overall.get(t.metric, peak.get(t.metric)) if run.results else None
        out.append({'target': t, 'measured': measured, 'ok': metrics.evaluate(t.metric, measured, float(t.value))})
    return out


@login_required
@require_POST
def run_start(request, plan_id):
    plan = get_object_or_404(PerfPlan, pk=plan_id)
    back = redirect(f"{reverse('perf_quick')}?project={plan.project_id}")
    if not plan.permission_confirmed:
        messages.error(request, 'Confirm that you are allowed to load this URL first (edit the plan).')
        return back
    if any(_refresh(r).active for r in plan.project.perf_runs.filter(status__in=['queued', 'running'])):
        messages.error(request, 'Another test of this project is still running. Wait for it to finish or stop it.')
        return back
    run = PerfRun.objects.create(project=plan.project, plan=plan, plan_name=plan.name, plan_version=plan.version, kind=plan.kind, url=plan.url,
                                 method=plan.method, stages=plan.stages, think_seconds=plan.think_seconds, created_by=request.user)
    ok, message = runner.start(run)
    if not ok:
        run.status, run.error, run.finished_at = 'failed', message, timezone.now()
        run.save(update_fields=['status', 'error', 'finished_at'])
        messages.error(request, message)
    return redirect('perf_run', run_id=run.pk)


@login_required
@require_POST
def run_stop(request, run_id):
    run = get_object_or_404(PerfRun, pk=run_id)
    if run.active:
        run.status = 'stopped'
        run.save(update_fields=['status'])
        runner.kill(run.k6_pid)
        messages.warning(request, 'Test stopped. What was measured until now is kept.')
    return redirect('perf_run', run_id=run.pk)


@login_required
def runs(request):
    ctx = _page_context(request)
    project = ctx['project']
    if project is not None:
        ctx['runs'] = [_refresh(r) for r in project.perf_runs.all()[:100]]
    ctx['tab'] = 'runs'
    return render(request, 'perftesting/runs.html', ctx)


def _live(run):
    """The numbers of a run: the saved results, or (while it is running) what k6 has written so far."""
    if run.status in ('queued', 'running'):
        parsed = runner.parse(runner.run_dir(run.pk) / 'samples.json', run.stages)
        return {k: v for k, v in parsed.items() if k != 't0'}
    return run.results or {}


@login_required
def run_detail(request, run_id):
    run = _refresh(get_object_or_404(PerfRun, pk=run_id))
    ctx = {'project': run.project, 'projects': Project.objects.all(), 'run': run, 'tab': 'runs', 'results': _live(run),
           'verdicts': verdicts(run) if run.status in ('finished', 'stopped') else []}
    return render(request, 'perftesting/run.html', ctx)


@login_required
def run_status(request, run_id):
    run = _refresh(get_object_or_404(PerfRun, pk=run_id))
    elapsed = int((timezone.now() - run.started_at).total_seconds()) if run.started_at and run.active else None
    return JsonResponse({'status': run.status, 'active': run.active, 'elapsed': elapsed, 'planned': run.planned_seconds,
                         'error': run.error, 'results': _live(run)})
