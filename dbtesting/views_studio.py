import json

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from . import explorer, export, joins, schema, studio
from .executor import NotReadOnly, PasswordRequired, QueryError, clear_runtime_password, set_runtime_password
from .models import DB_TYPES, DbConnection, DbStep
from projects.models import Project

from .views import _pick_project

MAX_STEPS_PER_PROJECT = 500


def _body(request):
    try:
        data = json.loads(request.body or b'{}')
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def clean_variables(rows):
    out = []
    for r in rows if isinstance(rows, list) else []:
        name = str(r.get('name', '')).strip()[:100] if isinstance(r, dict) else ''
        if not name or not all(ch.isalnum() or ch in '_.-$' for ch in name):
            continue
        try:
            row = max(1, int(r.get('row') or 1))
        except (TypeError, ValueError):
            row = 1
        out.append({'name': name, 'column': str(r.get('column', '')).strip()[:200], 'row': row,
                    'keep': bool(r.get('keep'))})
    return out[:100]


def clean_checks(rows):
    ops = {k for k, _ in studio.OPS}
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or r.get('op') not in ops:
            continue
        try:
            row = max(1, int(r.get('row') or 1))
        except (TypeError, ValueError):
            row = 1
        out.append({'column': str(r.get('column', '')).strip()[:200], 'row': row, 'op': r['op'],
                    'expected': str(r.get('expected', ''))[:2000]})
    return out[:100]


def step_json(s):
    return {'id': s.pk, 'name': s.name, 'connection': s.connection_id or 'all', 'sql': s.sql,
            'variables': s.variables, 'checks': s.checks, 'test_values': s.test_values}


@login_required
def studio_home(request):
    project, projects = _pick_project(request)
    return render(request, 'dbtesting/studio.html', {'project': project, 'projects': projects})


@login_required
def studio_data(request):
    project, _ = _pick_project(request)
    if project is None:
        return JsonResponse({'ok': False, 'error': 'No project.'}, status=404)
    return JsonResponse({
        'ok': True, 'project': {'id': project.pk, 'name': project.name},
        'connections': [{'id': c.pk, 'name': c.name, 'type': c.type_label, 'type_key': c.db_type,
                         'color': DB_TYPES.get(c.db_type, {}).get('color', '#64748b'),
                         'tables': len(schema.tables_of(c)), 'loaded': bool(c.schema_loaded_at),
                         'read_only': c.read_only, 'objects': explorer.supported(c.db_type)}
                        for c in project.db_connections.all()],
        'steps': [step_json(s) for s in project.db_steps.all()],
        'variables': studio.project_values(project),
        'categories': [{'key': k, 'label': l, 'icon': i} for k, l, i in explorer.CATEGORIES],
        'ops': [{'key': k, 'label': v, 'no_value': k in studio.NO_VALUE_OPS, 'rows': k in studio.ROW_OPS}
                for k, v in studio.OPS],
    })


def _query_error(exc, conn, extra=None):
    out = {'ok': False, 'error': str(exc), 'need_password': isinstance(exc, PasswordRequired),
          'connection': conn.pk, 'connection_name': conn.name}
    if extra:
        out.update(extra)
    return JsonResponse(out)


@login_required
def schema_data(request, conn_id):
    c = get_object_or_404(DbConnection, pk=conn_id)
    if request.GET.get('refresh') == '1' or not c.schema_loaded_at:
        try:
            schema.refresh(c)
        except QueryError as exc:
            return _query_error(exc, c, {'tables': schema.tables_of(c)})
    return JsonResponse({'ok': True, 'tables': schema.tables_of(c), 'relationships': joins.relationships(c)})


@login_required
def join_suggestions(request, conn_id):
    """Which tables could be joined to the ones already named in `?sql=`, and on what columns (see joins.suggest).
    Declared foreign keys first, then naming-convention guesses for whatever the catalog does not declare."""
    c = get_object_or_404(DbConnection, pk=conn_id)
    referenced = schema.referenced_tables(request.GET.get('sql') or '')
    return JsonResponse({'ok': True, 'suggestions': joins.suggest(c, referenced)})


@login_required
def explorer_list(request, conn_id, category):
    c = get_object_or_404(DbConnection, pk=conn_id)
    try:
        items = explorer.list_objects(c, category)
    except QueryError as exc:
        return _query_error(exc, c)
    return JsonResponse({'ok': True, 'supported': items is not None, 'items': items or []})


@login_required
def explorer_definition(request, conn_id):
    c = get_object_or_404(DbConnection, pk=conn_id)
    try:
        text = explorer.definition(c, request.GET.get('category', ''), request.GET.get('schema', ''),
                                   request.GET.get('name', ''))
    except QueryError as exc:
        return _query_error(exc, c)
    return JsonResponse({'ok': True, 'text': text})


@login_required
@require_POST
def connection_password(request):
    """A password typed in for one run of a connection whose own password is not saved. Kept in memory for this
    server process only (never written to the connection record) until it is cleared or the server restarts."""
    data = _body(request)
    c = get_object_or_404(DbConnection, pk=data.get('connection') or 0)
    if data.get('clear'):
        clear_runtime_password(c.pk)
        return JsonResponse({'ok': True})
    password = str(data.get('password') or '')
    if not password:
        return JsonResponse({'ok': False, 'error': 'Enter the password.'})
    set_runtime_password(c.pk, password)
    return JsonResponse({'ok': True})


@login_required
@require_POST
def studio_run(request):
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    result = studio.run_step(project, data.get('connection'), str(data.get('sql', '')),
                             variables=clean_variables(data.get('variables')), checks=clean_checks(data.get('checks')),
                             test_values=data.get('test_values') if isinstance(data.get('test_values'), dict) else {},
                             commit=bool(data.get('commit')), user=request.user, confirm=bool(data.get('confirm')))
    return JsonResponse(result)


@login_required
@require_POST
def step_save(request):
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    step = DbStep.objects.filter(pk=data.get('id') or 0, project=project).first()
    if step is None:
        if project.db_steps.count() >= MAX_STEPS_PER_PROJECT:
            return JsonResponse({'ok': False, 'error': 'Too many steps in this project.'}, status=400)
        step = DbStep(project=project, created_by=request.user,
                      position=(project.db_steps.order_by('-position').values_list('position', flat=True).first() or 0) + 1)
    conn_id = data.get('connection')
    step.connection = DbConnection.objects.filter(pk=conn_id or 0, project=project).first() \
        if conn_id not in (None, '', 'all') else None
    step.name = str(data.get('name') or 'Database step').strip()[:200] or 'Database step'
    step.sql = str(data.get('sql', ''))[:20000]
    step.variables = clean_variables(data.get('variables'))
    step.checks = clean_checks(data.get('checks'))
    tv = data.get('test_values')
    step.test_values = {str(k)[:100]: str(v)[:1000] for k, v in tv.items()} if isinstance(tv, dict) else {}
    step.save()
    return JsonResponse({'ok': True, 'step': step_json(step)})


@login_required
@require_POST
def step_delete(request, step_id):
    get_object_or_404(DbStep, pk=step_id).delete()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def step_reorder(request):
    data = _body(request)
    ids = [int(i) for i in data.get('ids', []) if str(i).isdigit()]
    steps = {s.pk: s for s in DbStep.objects.filter(pk__in=ids)}
    for pos, pk in enumerate(ids, 1):
        if pk in steps and steps[pk].position != pos:
            steps[pk].position = pos
            steps[pk].save(update_fields=['position'])
    return JsonResponse({'ok': True})


@login_required
@require_POST
def studio_explain(request):
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    tv = data.get('test_values') if isinstance(data.get('test_values'), dict) else {}
    return JsonResponse(studio.explain_step(project, data.get('connection'), str(data.get('sql', '')), tv, user=request.user))


@login_required
@require_POST
def studio_export(request):
    """The full answer of the query as a CSV or JSON download (up to 50,000 rows)."""
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    fmt = str(data.get('format', 'csv')).lower()
    if fmt not in export.FORMATS:
        return JsonResponse({'ok': False, 'error': 'Choose CSV or JSON.'}, status=400)
    tv = data.get('test_values') if isinstance(data.get('test_values'), dict) else {}
    try:
        conn, result = studio.export_rows(project, data.get('connection'), str(data.get('sql', '')), tv, user=request.user)
    except (QueryError, NotReadOnly) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    body, content_type, ext = export.render(fmt, result['columns'], result['rows'])
    response = HttpResponse(body, content_type=content_type)
    response['Content-Disposition'] = 'attachment; filename="' + export.file_name(data.get('name'), ext) + '"'
    response['X-Export-Rows'] = str(len(result['rows']))
    response['X-Export-Truncated'] = '1' if result['truncated'] else '0'
    return response

