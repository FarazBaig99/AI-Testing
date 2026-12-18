import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from dbtesting.views import _pick_project
from projects.models import Project

from . import entities, rules
from .models import SecConfig, SecEvidence, SecFinding, SecFindingHistory, SecRetest, SecTarget

CWE_RE = re.compile(r'^CWE-\d{1,5}$', re.I)
CVE_RE = re.compile(r'^CVE-\d{4}-\d{4,7}$', re.I)
OWASP = rules.OWASP_2025
SOURCES = ['Manual', 'API Testing', 'Database Testing', 'Automation Testing', 'Performance Testing', 'Penetration test', 'Code review', 'External scanner', 'Built-in scanner']


# ------------------------------------------------------------------ helpers
def _ctx(request, tab, **extra):
    project, projects = _pick_project(request)
    return {'project': project, 'projects': projects, 'tab': tab, **extra}


def _project_or_404(request):
    return get_object_or_404(Project, pk=request.POST.get('project') or 0)


def _log(finding, action, user, old='', new='', note=''):
    SecFindingHistory.objects.create(finding=finding, action=action, old=old[:60], new=new[:60], note=note, by=user)


def _back(url_name, project_id, *args):
    return redirect(f"{reverse(url_name, args=args)}?project={project_id}")


# ------------------------------------------------------------------ overview
def _bars(counter, order):
    """[{label, count, pct}] with the bar width relative to the largest count."""
    top = max(counter.values(), default=0) or 1
    return [{'label': k, 'count': counter.get(k, 0), 'pct': round(100 * counter.get(k, 0) / top)} for k in order]


def _posture(findings, cfg):
    """Per area: the highest risk level of its open findings. 'Not assessed' when nothing was recorded there, never Low."""
    out = []
    for area, name in rules.AREAS:
        rows = [f for f in findings if f.area == area]
        open_rows = [f for f in rows if f.is_open]
        rated = [f for f in open_rows if f.risk is not None]
        if not rows:
            level, note = None, 'Not assessed: no finding recorded'
        elif not open_rows:
            level, note = None, 'No open findings'
        elif not rated:
            level, note = None, f'{len(open_rows)} open, none rated yet'
        else:
            level = max((f.risk_level for f in rated), key=lambda lv: ['Low', 'Medium', 'High', 'Critical'].index(lv))
            note = f'{len(open_rows)} open, {len(rated)} rated'
        out.append({'name': name, 'level': level, 'note': note})
    return out


def _trend(findings, project, weeks=8):
    today = timezone.localdate()
    start = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
    rows = [{'week': start + timedelta(weeks=i), 'new': 0, 'resolved': 0, 'reopened': 0} for i in range(weeks)]

    def slot(day):
        i = (day - start).days // 7
        return rows[i] if 0 <= i < weeks else None
    for f in findings:
        s = slot(timezone.localtime(f.created_at).date())
        if s:
            s['new'] += 1
    for h in SecFindingHistory.objects.filter(finding__project=project, action='Status', new__in=['Fixed', 'Reopened']):
        s = slot(timezone.localtime(h.at).date())
        if s:
            s['resolved' if h.new == 'Fixed' else 'reopened'] += 1
    return rows


@login_required
def overview(request):
    ctx = _ctx(request, 'overview')
    project = ctx['project']
    if project is None:
        return render(request, 'securitytesting/overview.html', ctx)
    cfg = SecConfig.for_project(project)
    ctx['latest_scan'] = project.sec_scans.exclude(status__in=['Running', 'Failed', 'Interrupted']).first()
    findings = list(project.sec_findings.select_related('assignee'))
    by_status = Counter(f.status for f in findings)
    open_rows = [f for f in findings if f.is_open]
    sev = Counter(f.severity for f in findings)
    total_risk = sum(float(f.risk) for f in open_rows if f.risk is not None)
    envs = []
    for env in rules.ENVIRONMENTS:
        rows = [f for f in open_rows if f.environment == env]
        envs.append({'name': env, 'open': len(rows), **{s: sum(1 for f in rows if f.severity == s) for s in rules.SEVERITIES}})
    ctx.update({
        'total': len(findings), 'open': len(open_rows), 'fixed': by_status['Fixed'] + by_status['Closed'],
        'accepted': by_status['Risk Accepted'], 'false_positive': by_status['False Positive'],
        'overdue': sum(1 for f in open_rows if f.overdue), 'unrated': sum(1 for f in open_rows if f.risk is None),
        'rated_open': sum(1 for f in open_rows if f.risk is not None),
        'sev': {s: sev[s] for s in rules.SEVERITIES}, 'risk_points': round(total_risk, 1),
        'sev_bars': _bars(Counter(f.severity for f in open_rows), rules.SEVERITIES),
        'area_bars': _bars(Counter(f.area_name for f in open_rows), [n for _, n in rules.AREAS]),
        'status_bars': _bars(by_status, rules.STATUSES),
        'owasp_bars': _bars(Counter(f.owasp for f in open_rows if f.owasp), OWASP),
        'owasp_missing': sum(1 for f in open_rows if not f.owasp),
        'posture': _posture(findings, cfg), 'trend': _trend(findings, project), 'envs': envs,
        'targets': project.sec_targets.count(), 'authorized_targets': project.sec_targets.filter(authorized_at__isnull=False).count(),
        'requirements': project.sec_requirements.count(), 'plans': project.sec_plans.count(), 'method': rules.METHOD_TEXT,
    })
    return render(request, 'securitytesting/overview.html', ctx)


@login_required
def category_overview(request):
    """One card per OWASP Top 10:2025 category: how many open findings it has and the worst risk level among them -
    the "select the OWASP category" step of testing, without needing a separate scan engine per category."""
    ctx = _ctx(request, 'categories')
    project = ctx['project']
    if project is not None:
        open_rows = [f for f in project.sec_findings.all() if f.is_open]
        cards = []
        for cat in OWASP:
            rows = [f for f in open_rows if f.owasp == cat]
            rated = [f for f in rows if f.risk is not None]
            level = max((f.risk_level for f in rated), key=lambda lv: ['Low', 'Medium', 'High', 'Critical'].index(lv)) if rated else None
            cards.append({'id': cat.split(' ', 1)[0], 'name': cat.split(' ', 1)[1], 'full': cat, 'open': len(rows), 'level': level,
                          'note': f'{len(rows)} open, {len(rated)} rated' if rows else 'No open finding in this category yet'})
        ctx.update({'cards': cards, 'uncategorized': sum(1 for f in open_rows if not f.owasp)})
    return render(request, 'securitytesting/categories.html', ctx)


# ------------------------------------------------------------------ planning screens (one set of views for five entities)
def _entity_or_404(key):
    if key not in entities.ENTITIES:
        from django.http import Http404
        raise Http404('Unknown screen')
    return entities.ENTITIES[key]


@login_required
def entity_list(request, key):
    entity = _entity_or_404(key)
    ctx = _ctx(request, key, key=key, entity=entity, nav=entities.NAV)
    project = ctx['project']
    if project is not None:
        rows = []
        for obj in entity['model'].objects.filter(project=project):
            rows.append({'obj': obj, 'cells': [entities.cell(obj, c) for c in entity['columns']]})
        fields = []
        for f in entity['fields']:
            f = dict(f)
            if f['kind'] == 'refs':
                f['options'] = [(o.pk, f'{getattr(o, "code", "") or ""} {getattr(o, "title", None) or o.name}'.strip())
                                for o in entities.ENTITIES[f['choices']]['model'].objects.filter(project=project)]
            else:
                f['options'] = [entities.pair(c) for c in f['choices']]
            fields.append(f)
        ctx.update({'rows': rows, 'fields': fields, 'headers': [c.replace('_name', '').replace('_', ' ').capitalize() for c in entity['columns']]})
    return render(request, 'securitytesting/entity.html', ctx)


def _initial(obj, entity):
    data = {}
    for f in entity['fields']:
        if f['kind'] == 'refs':
            data[f['name']] = [o.pk for o in getattr(obj, f['name']).all()]
        else:
            value = getattr(obj, f['name'])
            data[f['name']] = value.isoformat() if hasattr(value, 'isoformat') else ('' if value is None else value)
    data['id'] = obj.pk
    return data


@login_required
def entity_json(request, key, pk):
    from django.http import JsonResponse
    entity = _entity_or_404(key)
    obj = get_object_or_404(entity['model'], pk=pk)
    return JsonResponse(_initial(obj, entity))


@login_required
@require_POST
def entity_save(request, key):
    entity = _entity_or_404(key)
    project = _project_or_404(request)
    back = _back('sec_entity', project.pk, key)
    values, refs, error = entities.clean(entity, request.POST, project)
    if error:
        messages.error(request, error)
        return back
    model = entity['model']
    obj = model.objects.filter(project=project, pk=request.POST.get('id') or 0).first()
    if obj is None:
        obj = model(project=project, **values)
        created = True
    else:
        for name, value in values.items():
            setattr(obj, name, value)
        if hasattr(obj, 'version'):
            obj.version += 1
        created = False
    obj.save()
    for name, objs in refs.items():
        getattr(obj, name).set(objs)
    messages.success(request, f'{entity["one"].capitalize()} {"saved" if created else "updated"}.')
    return back


@login_required
@require_POST
def entity_delete(request, key, pk):
    entity = _entity_or_404(key)
    obj = get_object_or_404(entity['model'], pk=pk)
    project_id = obj.project_id
    obj.delete()
    messages.success(request, f'{entity["one"].capitalize()} deleted.')
    return _back('sec_entity', project_id, key)


@login_required
@require_POST
def target_authorize(request, pk):
    """Record that someone with authority allowed testing this target (or take that back)."""
    target = get_object_or_404(SecTarget, pk=pk)
    back = _back('sec_entity', target.project_id, 'targets')
    if request.POST.get('revoke'):
        target.authorized_by, target.authorized_at = None, None
        target.save(update_fields=['authorized_by', 'authorized_at'])
        messages.warning(request, f'Authorization of "{target.name}" withdrawn.')
    elif not target.authorization.strip():
        messages.error(request, 'Write the authorization record first (who allowed it, ticket or e-mail reference), then authorize.')
    elif target.production and not request.POST.get('production_ok'):
        messages.error(request, 'This is a production target. Tick the box to confirm the owner approved testing the live system.')
    else:
        target.authorized_by, target.authorized_at = request.user, timezone.now()
        target.save(update_fields=['authorized_by', 'authorized_at'])
        messages.success(request, f'"{target.name}" is authorized for testing (recorded for {request.user.get_username()}).')
    return back


# ------------------------------------------------------------------ findings
@login_required
def findings(request):
    ctx = _ctx(request, 'findings')
    project = ctx['project']
    if project is None:
        return render(request, 'securitytesting/findings.html', ctx)
    g = request.GET
    qs = project.sec_findings.select_related('assignee', 'target')
    if g.get('status') == 'open':
        qs = qs.filter(status__in=rules.OPEN)
    elif g.get('status') in rules.STATUSES:
        qs = qs.filter(status=g['status'])
    for field in ('severity', 'area', 'environment', 'owasp'):
        if g.get(field):
            qs = qs.filter(**{field: g[field]})
    if g.get('q'):
        qs = qs.filter(Q(title__icontains=g['q']) | Q(code__icontains=g['q']) | Q(asset__icontains=g['q']) | Q(cve__icontains=g['q']))
    rows = list(qs)
    if g.get('overdue'):
        rows = [f for f in rows if f.overdue]
    ctx.update({'rows': rows, 'statuses': rules.STATUSES, 'severities': rules.SEVERITIES, 'areas': rules.AREAS, 'envs': rules.ENVIRONMENTS,
                'owasp_list': OWASP, 'f': g, 'form': _form_context(project)})
    return render(request, 'securitytesting/findings.html', ctx)


def _form_context(project, finding=None):
    return {'areas': rules.AREAS, 'envs': rules.ENVIRONMENTS, 'severities': rules.SEVERITIES, 'owasp': OWASP, 'sources': SOURCES, 'users': User.objects.filter(is_active=True).order_by('username'),
            'targets': project.sec_targets.all(), 'factors': rules.FACTORS, 'finding': finding}


def _int_or_none(raw, low, high, label):
    raw = (raw or '').strip()
    if not raw:
        return None, ''
    if not raw.isdigit() or not low <= int(raw) <= high:
        return None, f'{label} must be a whole number from {low} to {high}.'
    return int(raw), ''


def _clean_finding(post, project):
    """(values, error). Everything a reviewer typed is checked; the risk score is worked out, never typed."""
    v = {'title': post.get('title', '').strip()[:300], 'asset': post.get('asset', '').strip()[:500], 'module': post.get('module', '').strip()[:150],
         'description': post.get('description', '').strip(), 'impact': post.get('impact', '').strip(),
         'remediation': post.get('remediation', '').strip(), 'defect_ref': post.get('defect_ref', '').strip()[:200],
         'owasp': post.get('owasp', '').strip(), 'cwe': post.get('cwe', '').strip().upper(), 'cve': post.get('cve', '').strip().upper()}
    if not v['title']:
        return None, 'Give the finding a title.'
    v['area'] = post.get('area', 'web')
    v['environment'] = post.get('environment', 'QA')
    v['severity'] = post.get('severity', 'Medium')
    v['source'] = post.get('source', 'Manual')
    if v['area'] not in rules.AREA_NAMES or v['environment'] not in rules.ENVIRONMENTS or v['severity'] not in rules.SEVERITIES:
        return None, 'Choose the area, environment and severity from the lists.'
    if v['source'] not in SOURCES:
        return None, 'Choose the source from the list.'
    if v['owasp'] and v['owasp'] not in OWASP:
        return None, 'Choose the OWASP category from the list.'
    if v['cwe'] and not CWE_RE.match(v['cwe']):
        return None, 'CWE must look like CWE-79.'
    if v['cve'] and not CVE_RE.match(v['cve']):
        return None, 'CVE must look like CVE-2024-12345.'
    cvss = (post.get('cvss') or '').strip()
    try:
        v['cvss'] = Decimal(cvss) if cvss else None
    except InvalidOperation:
        return None, 'CVSS must be a number from 0 to 10.'
    if v['cvss'] is not None and not Decimal(0) <= v['cvss'] <= Decimal(10):
        return None, 'CVSS must be a number from 0 to 10.'
    for key, label in rules.FACTORS:
        v[key], error = _int_or_none(post.get(key), 1, 5, label)
        if error:
            return None, error
    target = post.get('target', '')
    v['target'] = project.sec_targets.filter(pk=target).first() if target.isdigit() else None
    if target and v['target'] is None:
        return None, 'That target is not part of this project.'
    assignee = post.get('assignee', '')
    v['assignee'] = User.objects.filter(pk=assignee, is_active=True).first() if assignee.isdigit() else None
    if assignee and v['assignee'] is None:
        return None, 'That person does not exist.'
    due = (post.get('due_date') or '').strip()
    try:
        v['due_date'] = datetime.strptime(due, '%Y-%m-%d').date() if due else None
    except ValueError:
        return None, 'The due date must be a date.'
    return v, ''


@login_required
@require_POST
def finding_save(request):
    project = _project_or_404(request)
    values, error = _clean_finding(request.POST, project)
    finding = project.sec_findings.filter(pk=request.POST.get('id') or 0).first()
    if error:
        messages.error(request, error)
        return _back('sec_finding', project.pk, finding.pk) if finding else _back('sec_findings', project.pk)
    cfg = SecConfig.for_project(project)
    if finding is None:
        finding = SecFinding(project=project, reported_by=request.user, **values)
        finding.recalculate(cfg)
        finding.due_date = finding.due_date or finding.default_due(cfg)
        finding.save()
        _log(finding, 'Created', request.user, new='New', note=f'Source: {finding.source}')
        messages.success(request, f'{finding.code} recorded.')
        return _back('sec_finding', project.pk, finding.pk)
    before = {k: getattr(finding, k) for k in ('severity', 'assignee', 'due_date', 'cvss')}
    risk_before = finding.risk
    for key, value in values.items():
        setattr(finding, key, value)
    finding.recalculate(cfg)
    finding.save()
    if before['severity'] != finding.severity:
        _log(finding, 'Severity changed', request.user, before['severity'], finding.severity)
    if before['assignee'] != finding.assignee:
        _log(finding, 'Assignee changed', request.user, str(before['assignee'] or ''), str(finding.assignee or ''))
    if before['due_date'] != finding.due_date:
        _log(finding, 'Due date changed', request.user, str(before['due_date'] or ''), str(finding.due_date or ''))
    if risk_before != finding.risk:
        _log(finding, 'Risk changed', request.user, str(risk_before if risk_before is not None else 'Not rated'),
             str(finding.risk if finding.risk is not None else 'Not rated'))
    _log(finding, 'Edited', request.user)
    messages.success(request, f'{finding.code} updated.')
    return _back('sec_finding', project.pk, finding.pk)


@login_required
def finding_detail(request, pk):
    finding = get_object_or_404(SecFinding.objects.select_related('project', 'assignee', 'target', 'duplicate_of'), pk=pk)
    projects = Project.objects.order_by('name')
    cfg = SecConfig.for_project(finding.project)
    others = finding.project.sec_findings.exclude(pk=finding.pk).order_by('code')
    return render(request, 'securitytesting/finding.html', {
        'project': finding.project, 'projects': projects, 'tab': 'findings', 'f': finding, 'form': _form_context(finding.project, finding),
        'evidence': finding.evidence.all(), 'history': finding.history.select_related('by'), 'retests': finding.retests.select_related('by'),
        'others': others, 'cfg': cfg, 'kinds': ['Note', 'Request/response', 'Scan log', 'Screenshot reference', 'Code reference']})


@login_required
@require_POST
def finding_move(request, pk):
    finding = get_object_or_404(SecFinding, pk=pk)
    back = _back('sec_finding', finding.project_id, finding.pk)
    target, note = request.POST.get('status', ''), request.POST.get('note', '').strip()
    if not rules.can_move(finding.status, target):
        messages.error(request, f'A finding that is "{finding.status}" cannot be moved to "{target}".')
    elif target in rules.NEEDS_REASON and not note:
        messages.error(request, f'Write the justification for "{target}". It is kept in the history.')
    elif target == 'Assigned' and finding.assignee_id is None:
        messages.error(request, 'Choose the assignee (Edit the finding) before it is Assigned.')
    elif target == 'Duplicate' and not finding.project.sec_findings.exclude(pk=finding.pk).filter(pk=request.POST.get('duplicate_of') or 0).exists():
        messages.error(request, 'Choose which finding this duplicates.')
    else:
        old = finding.status
        finding.status = target
        if target in rules.NEEDS_REASON:
            finding.reason, finding.decided_by = note, request.user
        if target == 'Duplicate':
            finding.duplicate_of = finding.project.sec_findings.get(pk=request.POST['duplicate_of'])
        finding.save()
        _log(finding, 'Status', request.user, old, target, note)
        messages.success(request, f'{finding.code} is now {target}.')
    return back


@login_required
@require_POST
def finding_retest(request, pk):
    """The result of the retest decides: passed -> Fixed, failed -> Reopened."""
    finding = get_object_or_404(SecFinding, pk=pk)
    back = _back('sec_finding', finding.project_id, finding.pk)
    result, note = request.POST.get('result'), request.POST.get('note', '').strip()
    if finding.status != 'Ready for Retest':
        messages.error(request, 'Only a finding that is Ready for Retest can be retested.')
    elif result not in ('pass', 'fail'):
        messages.error(request, 'Choose the result of the retest.')
    elif result == 'fail' and not note:
        messages.error(request, 'Say what you saw: why does the vulnerability still exist?')
    else:
        SecRetest.objects.create(finding=finding, passed=result == 'pass', note=note, by=request.user)
        new = 'Fixed' if result == 'pass' else 'Reopened'
        old, finding.status = finding.status, new
        if new == 'Reopened':
            finding.reason, finding.decided_by = note, request.user
        finding.save()
        _log(finding, 'Status', request.user, old, new, f'Retest {"passed" if result == "pass" else "failed"}. {note}'.strip())
        messages.success(request, f'Retest {"passed: the finding is Fixed" if result == "pass" else "failed: the finding is Reopened"}.')
    return back


@login_required
@require_POST
def finding_evidence(request, pk):
    finding = get_object_or_404(SecFinding, pk=pk)
    back = _back('sec_finding', finding.project_id, finding.pk)
    title, content = request.POST.get('title', '').strip()[:200], request.POST.get('content', '')
    if not title:
        messages.error(request, 'Give the evidence a title.')
        return back
    clean, removed = rules.redact(content)
    SecEvidence.objects.create(finding=finding, kind=request.POST.get('kind', 'Note')[:20], title=title, content=clean, redactions=removed, added_by=request.user)
    _log(finding, 'Evidence added', request.user, note=title)
    if removed:
        messages.warning(request, f'Evidence saved. {removed} secret value(s) were removed before saving: evidence never keeps real secrets.')
    else:
        messages.success(request, 'Evidence saved.')
    return back


@login_required
@require_POST
def finding_delete(request, pk):
    finding = get_object_or_404(SecFinding, pk=pk)
    project_id = finding.project_id
    finding.delete()
    messages.success(request, 'Finding deleted.')
    return _back('sec_findings', project_id)


# ------------------------------------------------------------------ scoring settings
@login_required
def config(request):
    ctx = _ctx(request, 'config')
    project = ctx['project']
    if project is not None:
        cfg = SecConfig.for_project(project)
        ctx.update({'cfg': cfg, 'method': rules.METHOD_TEXT,
                    'sev_rows': [(s, cfg['severity_base'][s], cfg['remediation_days'][s]) for s in rules.SEVERITIES],
                    'weight_rows': [(key, label, cfg['weights'][key]) for key, label in rules.FACTORS]})
    return render(request, 'securitytesting/config.html', ctx)


@login_required
@require_POST
def config_save(request):
    project = _project_or_404(request)
    cfg, error = rules.clean_config(request.POST)
    if error:
        messages.error(request, error)
    else:
        row, _ = SecConfig.objects.get_or_create(project=project)
        row.settings, row.updated_by = cfg, request.user
        row.save()
        updated = 0
        for f in project.sec_findings.all():
            before = f.risk
            f.recalculate(cfg)
            if before != f.risk:
                f.save(update_fields=['risk'])
                updated += 1
        messages.success(request, f'Scoring settings saved. {updated} finding(s) got a new risk score.')
    return _back('sec_config', project.pk)


# ------------------------------------------------------------------ broken links
import threading            # noqa: E402
import urllib.parse         # noqa: E402

from django.db import connection  # noqa: E402

from . import linkcheck  # noqa: E402
from .models import SecLinkResult, SecLinkScan  # noqa: E402

_THREADS = {}


def _refresh_stale():
    """A scan marked Running whose thread is gone (server restarted) can never finish: say so."""
    for s in SecLinkScan.objects.filter(status='Running'):
        t = _THREADS.get(s.pk)
        if not t or not t.is_alive():
            s.status, s.message, s.finished_at = 'Interrupted', 'The server restarted while this check was running.', timezone.now()
            s.save(update_fields=['status', 'message', 'finished_at'])


def run_scan(scan_id, password):
    """Do the crawl and save the outcome. The password lives only in this call."""
    scan = SecLinkScan.objects.get(pk=scan_id)

    def progress(**k):
        SecLinkScan.objects.filter(pk=scan_id).update(pages=k['pages'], links=k['links'], broken=k['broken'], current=k['current'][:500])

    def stop():
        return SecLinkScan.objects.filter(pk=scan_id, stop_requested=True).exists()

    try:
        out = linkcheck.crawl(scan.start_url, scan.username, password, scan.login_url, scan.include_external,
                              scan.verify_ssl, should_stop=stop, progress=progress)
    except Exception as e:      # noqa: BLE001
        SecLinkScan.objects.filter(pk=scan_id).update(status='Failed', message=f'{type(e).__name__}: {e}'[:300], finished_at=timezone.now())
        return
    rows = []
    for url, r in out['results'].items():
        broken = linkcheck.is_broken(r)
        rows.append(SecLinkResult(scan_id=scan_id, url=url[:1000], kind=r['kind'], status_code=r['status'], error=r['error'][:250],
                                  reason=linkcheck.describe(r)[:250], broken=broken, skipped=r['skipped'][:250],
                                  redirected_to=(r['final_url'][:1000] if r['final_url'] != url and not r['error'] else ''),
                                  found_on=r['found_on'][:1000], count=r['count'], text=r['text'][:150], ms=r['ms']))
    SecLinkResult.objects.bulk_create(rows)
    stopped = SecLinkScan.objects.filter(pk=scan_id, stop_requested=True).exists()
    if not out['ok']:
        status, msg = 'Failed', out['message']
    elif stopped:
        status, msg = 'Stopped', 'Stopped before every page was visited.'
    else:
        status = 'Completed'
        msg = 'The page limit was reached: more pages may exist.' if out['limit_hit'] else ''
    SecLinkScan.objects.filter(pk=scan_id).update(
        status=status, message=msg[:300], logged_in=out['logged_in'], pages=out['pages'], links=len(rows),
        broken=sum(1 for x in rows if x.broken), current='', finished_at=timezone.now())


def _launch(scan_id, password):
    def target():
        try:
            run_scan(scan_id, password)
        finally:
            connection.close()
    t = threading.Thread(target=target, daemon=True)
    _THREADS[scan_id] = t
    t.start()


@login_required
def links(request):
    ctx = _ctx(request, 'links')
    project = ctx['project']
    if project is not None:
        _refresh_stale()
        ctx['scans'] = SecLinkScan.objects.filter(project=project)[:30]
        ctx['targets'] = [t for t in project.sec_targets.filter(kind='web') if t.authorized]
    return render(request, 'securitytesting/links.html', ctx)


@login_required
@require_POST
def link_start(request):
    project = _project_or_404(request)
    back = _back('sec_links', project.pk)
    url = (request.POST.get('start_url') or '').strip()
    login_url = (request.POST.get('login_url') or '').strip()
    for label, value in (('Website address', url), ('Login page', login_url)):
        if value and (urllib.parse.urlsplit(value).scheme not in ('http', 'https') or not urllib.parse.urlsplit(value).hostname):
            messages.error(request, f'{label} must start with http:// or https:// and be a full address.')
            return back
    if not url:
        messages.error(request, 'Enter the website address to check.')
        return back
    username, password = (request.POST.get('username') or '').strip(), request.POST.get('password') or ''
    if bool(username) != bool(password):
        messages.error(request, 'Give both user name and password, or leave both empty to check without logging in.')
        return back
    if not request.POST.get('permission'):
        messages.error(request, 'Tick the box to confirm you are allowed to check this website.')
        return back
    _refresh_stale()
    if SecLinkScan.objects.filter(project=project, status='Running').exists():
        messages.error(request, 'A link check is already running for this project. Wait for it or stop it first.')
        return back
    scan = SecLinkScan.objects.create(project=project, start_url=url[:500], login_url=login_url[:500], username=username[:150],
                                      include_external=bool(request.POST.get('external')),
                                      verify_ssl=not request.POST.get('insecure'), started_by=request.user)
    _launch(scan.pk, password)
    return redirect('sec_link_scan', scan.pk)


@login_required
def link_scan(request, pk):
    _refresh_stale()
    scan = get_object_or_404(SecLinkScan, pk=pk)
    request.GET = request.GET.copy()
    request.GET['project'] = scan.project_id
    ctx = _ctx(request, 'links', scan=scan)
    show = request.GET.get('show') or 'broken'
    qs = scan.results.all()
    counts = {'broken': qs.filter(broken=True).count(), 'redirect': qs.exclude(redirected_to='').filter(broken=False).count(),
              'skipped': qs.exclude(skipped='').count(), 'all': qs.count()}
    if show == 'broken':
        qs = qs.filter(broken=True)
    elif show == 'redirect':
        qs = qs.exclude(redirected_to='').filter(broken=False)
    elif show == 'skipped':
        qs = qs.exclude(skipped='')
    elif show == 'ok':
        qs = qs.filter(broken=False, skipped='')
    ctx.update(rows=qs[:1000], counts=counts, show=show, truncated=qs.count() > 1000)
    return render(request, 'securitytesting/link_scan.html', ctx)


@login_required
@require_POST
def link_stop(request, pk):
    scan = get_object_or_404(SecLinkScan, pk=pk)
    SecLinkScan.objects.filter(pk=pk, status='Running').update(stop_requested=True)
    messages.info(request, 'Stop requested: the check ends after the page being read.')
    return redirect('sec_link_scan', scan.pk)


@login_required
@require_POST
def link_delete(request, pk):
    scan = get_object_or_404(SecLinkScan, pk=pk)
    if scan.running:
        messages.error(request, 'Stop the check before deleting it.')
        return redirect('sec_link_scan', pk)
    project_id = scan.project_id
    scan.delete()
    return _back('sec_links', project_id)


# ------------------------------------------------------------------ built-in scanners
import os  # noqa: E402

from . import runner  # noqa: E402
from .models import SecScan  # noqa: E402
from .scanners import ports as port_scanner  # noqa: E402

WEB_KINDS, HOST_KINDS = ('web', 'api', 'endpoint'), ('web', 'api', 'endpoint', 'server')


def _host(location):
    loc = (location or '').strip()
    return (urllib.parse.urlsplit(loc if '://' in loc else '//' + loc).hostname or '').lower()


@login_required
def scanners(request):
    ctx = _ctx(request, 'scanners')
    project = ctx['project']
    if project is not None:
        runner.refresh_stale()
        ok = [t for t in project.sec_targets.all() if t.authorized]
        ctx.update(scans=SecScan.objects.filter(project=project)[:30], web_targets=[t for t in ok if t.kind in WEB_KINDS],
                   host_targets=[t for t in ok if t.kind in HOST_KINDS], repo_targets=[t for t in ok if t.kind == 'repo'],
                   unauthorized=project.sec_targets.filter(authorized_at__isnull=True).count())
    return render(request, 'securitytesting/scanners.html', ctx)


@login_required
@require_POST
def scan_start(request):
    project = _project_or_404(request)
    back = _back('sec_scanners', project.pk)
    kind = request.POST.get('kind')
    target = SecTarget.objects.filter(pk=request.POST.get('target') or 0, project=project).first()
    if kind not in dict(SecScan.KINDS):
        messages.error(request, 'Choose a scanner.')
        return back
    if not target:
        messages.error(request, 'Choose a target. Add one under Planning > Scope & Targets.')
        return back
    if not target.authorized:
        messages.error(request, f'"{target.name}" is not authorized. Write its authorization record and authorize it under Planning > Scope & Targets first.')
        return back
    if not request.POST.get('permission'):
        messages.error(request, 'Tick the box to confirm the target owner allows this scan.')
        return back
    params, location, password = {}, '', ''
    extra = (request.POST.get('extra') or '').strip()
    if kind == 'web':
        if target.kind not in WEB_KINDS:
            messages.error(request, 'A web scan needs a web application, API or endpoint target.')
            return back
        location = extra or target.location
        if urllib.parse.urlsplit(location).scheme not in ('http', 'https') or _host(location) != _host(target.location):
            messages.error(request, 'The address must be a full http(s) address on the same host as the authorized target.')
            return back
        username, password = (request.POST.get('username') or '').strip(), request.POST.get('password') or ''
        if bool(username) != bool(password):
            messages.error(request, 'Give both user name and password, or neither.')
            return back
        params = {'username': username, 'login_url': (request.POST.get('login_url') or '').strip()[:500], 'active': bool(request.POST.get('active')),
                  'insecure': bool(request.POST.get('insecure'))}
        if params['login_url'] and _host(params['login_url']) != _host(target.location):
            messages.error(request, 'The login page must be on the same host as the target.')
            return back
    elif kind == 'sqli':
        if target.kind not in WEB_KINDS:
            messages.error(request, 'A SQL injection test needs a web application, API or endpoint target.')
            return back
        location = extra or target.location
        if urllib.parse.urlsplit(location).scheme not in ('http', 'https') or _host(location) != _host(target.location):
            messages.error(request, 'The address must be a full http(s) address on the same host as the authorized target.')
            return back
        username, password = (request.POST.get('username') or '').strip(), request.POST.get('password') or ''
        if bool(username) != bool(password):
            messages.error(request, 'Give both user name and password, or neither.')
            return back
        params = {'username': username, 'login_url': (request.POST.get('login_url') or '').strip()[:500], 'insecure': bool(request.POST.get('insecure'))}
        if params['login_url'] and _host(params['login_url']) != _host(target.location):
            messages.error(request, 'The login page must be on the same host as the target.')
            return back
    elif kind == 'ports':
        if target.kind not in HOST_KINDS:
            messages.error(request, 'A port scan needs a server, web, API or endpoint target.')
            return back
        location = _host(target.location)
        try:
            port_scanner.parse_ports(extra)
        except ValueError as e:
            messages.error(request, str(e))
            return back
        params = {'ports': extra}
    else:
        if target.kind != 'repo':
            messages.error(request, 'A source scan needs a "Source code repository" target whose location is a folder on this server.')
            return back
        root = os.path.realpath(target.location)
        location = os.path.realpath(os.path.join(root, extra)) if extra else root
        if not os.path.isdir(root):
            messages.error(request, f'The folder "{target.location}" does not exist on this server.')
            return back
        if os.path.commonpath([root, location]) != root or not os.path.isdir(location):
            messages.error(request, 'The sub-folder must exist inside the authorized folder.')
            return back
        params = {'online': bool(request.POST.get('online'))}
    runner.refresh_stale()
    if SecScan.objects.filter(project=project, status='Running').exists():
        messages.error(request, 'A scan is already running for this project. Wait for it or stop it first.')
        return back
    scan = SecScan.objects.create(project=project, kind=kind, target=target, location=location, params=params, started_by=request.user)
    runner.launch(scan.pk, password)
    return redirect('sec_scan', scan.pk)


@login_required
def scan_detail(request, pk):
    runner.refresh_stale()
    scan = get_object_or_404(SecScan, pk=pk)
    request.GET = request.GET.copy()
    request.GET['project'] = scan.project_id
    ctx = _ctx(request, 'scanners', scan=scan, found=scan.findings.all())
    return render(request, 'securitytesting/scan.html', ctx)


@login_required
@require_POST
def scan_stop(request, pk):
    SecScan.objects.filter(pk=pk, status='Running').update(stop_requested=True)
    messages.info(request, 'Stop requested.')
    return redirect('sec_scan', pk)


@login_required
@require_POST
def scan_delete(request, pk):
    scan = get_object_or_404(SecScan, pk=pk)
    if scan.running:
        messages.error(request, 'Stop the scan before deleting it.')
        return redirect('sec_scan', pk)
    project_id = scan.project_id
    scan.delete()               # findings it created stay: they have their own life cycle
    return _back('sec_scanners', project_id)


# ------------------------------------------------------------------ repeater (Burp Repeater style manual request)
from . import repeater as _repeater  # noqa: E402
from .models import SecRepeaterLog  # noqa: E402


@login_required
def repeater(request):
    ctx = _ctx(request, 'repeater')
    project = ctx['project']
    if project is not None:
        ctx['history'] = SecRepeaterLog.objects.filter(project=project)[:30]
        show_id = request.GET.get('show')
        ctx['result'] = SecRepeaterLog.objects.filter(project=project, pk=show_id).first() if show_id else None
        ctx['targets'] = [t for t in project.sec_targets.all() if t.authorized]
    return render(request, 'securitytesting/repeater.html', ctx)


@login_required
@require_POST
def repeater_send(request):
    project = _project_or_404(request)
    back = _back('sec_repeater', project.pk)
    url = (request.POST.get('url') or '').strip()
    method = (request.POST.get('method') or 'GET').strip().upper()
    if urllib.parse.urlsplit(url).scheme not in ('http', 'https') or not urllib.parse.urlsplit(url).hostname:
        messages.error(request, 'The address must start with http:// or https:// and be a full address.')
        return back
    host = urllib.parse.urlsplit(url).hostname.lower()
    authorized = [t for t in project.sec_targets.all() if t.authorized and _host(t.location) == host]
    if not authorized:
        messages.error(request, f'"{host}" is not an authorized target of this project. Add and authorize it under Planning > Scope & Targets first.')
        return back
    if not request.POST.get('permission'):
        messages.error(request, 'Tick the box to confirm you are allowed to send requests to this target.')
        return back
    login_url = (request.POST.get('login_url') or '').strip()
    if login_url and _host(login_url) != host:
        messages.error(request, 'The login page must be on the same host as the address.')
        return back
    username, password = (request.POST.get('username') or '').strip(), request.POST.get('password') or ''
    if bool(username) != bool(password):
        messages.error(request, 'Give both user name and password, or neither.')
        return back
    headers_text, body = request.POST.get('headers', ''), request.POST.get('body', '')
    r = _repeater.send(url, method, headers_text, body, username, password, login_url, not request.POST.get('insecure'))
    clean_req_headers, n1 = rules.redact(headers_text)
    clean_req_body, n2 = rules.redact(body)
    if r['ok']:
        resp_headers_text = '\n'.join(f'{k}: {v}' for k, v in r['headers'])
        clean_resp_headers, n3 = rules.redact(resp_headers_text)
        clean_resp_body, n4 = rules.redact(r['body'])
        log = SecRepeaterLog.objects.create(project=project, method=method, url=url[:1000], request_headers=clean_req_headers[:4000],
                                            request_body=clean_req_body[:8000], ok=True, status_code=r['status'], response_headers=clean_resp_headers[:4000],
                                            response_body=clean_resp_body[:20000], response_truncated=r['truncated'], logged_in=r['logged_in'], ms=r['ms'], by=request.user)
        if n1 + n2 + n3 + n4:
            messages.warning(request, f'Sent. {n1 + n2 + n3 + n4} secret value(s) were removed before saving this request/response.')
    else:
        log = SecRepeaterLog.objects.create(project=project, method=method, url=url[:1000], request_headers=clean_req_headers[:4000],
                                            request_body=clean_req_body[:8000], ok=False, error=r['message'][:300], by=request.user)
        messages.error(request, r['message'])
    return redirect(f"{reverse('sec_repeater')}?project={project.pk}&show={log.pk}")


@login_required
@require_POST
def repeater_delete(request, pk):
    log = get_object_or_404(SecRepeaterLog, pk=pk)
    project_id = log.project_id
    log.delete()
    return _back('sec_repeater', project_id)
