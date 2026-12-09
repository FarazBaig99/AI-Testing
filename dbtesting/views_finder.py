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


@login_required
@require_POST
def finder_columns(request):
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    name = str(data.get('column', '')).strip()[:200]
    if not name:
        return JsonResponse({'ok': False, 'error': 'Enter a column name.'}, status=400)
    connections = _connections(project, data.get('connection'))
    return JsonResponse({'ok': True, 'results': finder.find_columns(connections, name)})


@login_required
@require_POST
def finder_value(request):
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    value = str(data.get('value', '')).strip()[:MAX_VALUE_LEN]
    if not value:
        return JsonResponse({'ok': False, 'error': 'Enter a value.'}, status=400)
    connections = _connections(project, data.get('connection'))
    results = finder.find_value(connections, value, full_row=bool(data.get('full_row')),
                                row_limit=data.get('row_limit') or finder.DEFAULT_ROW_LIMIT)
    return JsonResponse({'ok': True, 'results': results})
