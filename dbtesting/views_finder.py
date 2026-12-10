from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from projects.models import Project

from . import finder, schema
from .views import _pick_project
from .views_studio import _body

MAX_VALUE_LEN = 300
SUPPORTED_TYPES = set(schema.QUERIES) | {'sqlite'}


@login_required
def finder_home(request):
    project, projects = _pick_project(request)
    return render(request, 'dbtesting/finder.html', {'project': project, 'projects': projects})


@login_required
def finder_data(request):
    project, _ = _pick_project(request)
    if project is None:
        return JsonResponse({'ok': False, 'error': 'No project.'}, status=404)
    return JsonResponse({'ok': True, 'connections': [
        {'id': c.pk, 'name': c.name, 'type': c.type_label, 'supported': c.db_type in SUPPORTED_TYPES}
        for c in project.db_connections.all()]})


def _connections(project, connection_id):
    if connection_id in ('all', '', None):
        return [c for c in project.db_connections.all() if c.db_type in SUPPORTED_TYPES]
    c = project.db_connections.filter(pk=connection_id).first()
    return [c] if c and c.db_type in SUPPORTED_TYPES else []


def _terms(raw):
    """A clean list of terms from either a JSON array (the Finder UI's "+ Add" rows - kept in order, not
    deduplicated, so it stays aligned with the per-gap AND/OR list sent alongside it) or a comma-separated,
    deduplicated string (kept for anyone calling the endpoint directly without per-gap operators)."""
    if isinstance(raw, list):
        out = [str(item).strip()[:MAX_VALUE_LEN] for item in raw if str(item).strip()]
        return out[:finder.MAX_TERMS]
    return finder.split_terms(str(raw or '')[:MAX_VALUE_LEN])


def _ops(raw):
    """A plain list of 'and'/'or' strings - one per gap between consecutive terms - straight from the request;
    finder.find pads/truncates it to fit however many terms actually survive."""
    return [str(o).lower() for o in raw] if isinstance(raw, list) else []


@login_required
@require_POST
def finder_search(request):
    """One or more column names, one or more values, or both together (see finder.find for exactly what that
    combination means). Every result names both the column and the value that matched, so combining several of
    each is never ambiguous. column_ops/value_ops: one 'and'/'or' per gap between consecutive columns/values, so
    e.g. ['user_id', 'id', 'legal_name'] with ops ['or', 'and'] means (user_id OR id) AND legal_name."""
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    columns = _terms(data.get('columns'))
    values = _terms(data.get('values'))
    if not columns and not values:
        return JsonResponse({'ok': False, 'error': 'Enter a column name, a value, or both.'}, status=400)
    connections = _connections(project, data.get('connection'))
    results = finder.find(connections, columns=columns, values=values, full_row=bool(data.get('full_row')),
                          row_limit=data.get('row_limit') or finder.DEFAULT_ROW_LIMIT,
                          column_ops=_ops(data.get('column_ops')), value_ops=_ops(data.get('value_ops')))
    return JsonResponse({'ok': True, 'results': results, 'mode': 'value' if values else 'schema'})
