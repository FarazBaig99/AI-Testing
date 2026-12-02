import json
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.views.decorators.http import require_POST

from apitesting.models import Environment
from apitesting.workspace import get_selection
from projects.models import Project

from .connect import test_connection
from .models import CATEGORIES, DB_TYPES, DbConnection
from .specs import option_names, spec_for


def _port(value, db_type):
    try:
        port = int(value)
        return port if 1 <= port <= 65535 else None
    except (TypeError, ValueError):
        return DB_TYPES.get(db_type, {}).get('port') or None


def _pick_project(request):
    projects = list(Project.objects.order_by('name'))
    wanted = request.GET.get('project') or request.POST.get('project')
    project = next((p for p in projects if str(p.pk) == str(wanted)), None)
    if project is None:
        selected = list(get_selection(request))
        project = next((p for p in projects if p.pk in selected), projects[0] if projects else None)
    return project, projects


def _options(post, spec):
    out = {}
    for name in option_names(spec):
        if name in ('opt_save_password', 'opt_ssl'):
            out[name] = post.get(name) == 'on'
        elif post.get(name, '').strip():
            out[name] = post[name].strip()[:500]
    return out


def _next(request):
    nxt = request.GET.get('next') or request.POST.get('next') or ''
    return nxt if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}) else ''


@login_required
def db_config(request):
    project, projects = _pick_project(request)
    if project is None:
        messages.error(request, 'Create a project first.')
        return redirect('api_workspace')
    nxt = _next(request)
    here = f"{reverse('db_config')}?project={project.pk}" + (f"&next={quote(nxt)}" if nxt else '')
    if request.method == 'POST':
        conn = DbConnection.objects.filter(pk=request.POST.get('id') or 0, project=project).first() \
            or DbConnection(project=project, created_by=request.user)
        db_type = request.POST.get('db_type')
        name = request.POST.get('name', '').strip()[:100]
        if db_type not in DB_TYPES or not name:
            messages.error(request, 'Give the connection a name and choose a database type.')
            return redirect(here)
        if DbConnection.objects.filter(project=project, name=name).exclude(pk=conn.pk).exists():
            messages.error(request, f'A connection named "{name}" already exists in this project.')
            return redirect(here)
        conn.name, conn.db_type = name, db_type
        conn.host = request.POST.get('host', '').strip()[:255]
        conn.port = _port(request.POST.get('port'), db_type) if not DB_TYPES[db_type]['file'] else None
        conn.database = request.POST.get('database', '').strip()[:255]
        conn.username = request.POST.get('username', '').strip()[:255]
        spec = spec_for(db_type, DB_TYPES[db_type]['db_label'])
        conn.options = _options(request.POST, spec)
        if request.POST.get('password'):               # blank keeps the saved password
            conn.password = request.POST['password'][:255]
        if any(f['name'] == 'opt_save_password' for f in spec['auth']) and not conn.options.get('opt_save_password'):
            conn.password = ''                          # "Save password" unticked
        conn.environment = Environment.objects.filter(pk=request.POST.get('environment') or 0,
                                                      project=project).first()
        conn.save()
        messages.success(request, f'Database connection "{conn.name}" saved.')
        return redirect(nxt or here)
    edit = DbConnection.objects.filter(pk=request.GET.get('edit') or 0, project=project).first()
    return render(request, 'dbtesting/config.html', {
        'project': project, 'projects': projects, 'edit': edit, 'here': here, 'next': nxt,
        'preset_env': int(request.GET['env']) if request.GET.get('env', '').isdigit() else None,
        'back': nxt or reverse('api_workspace'),
        'show_form': bool(edit) or request.GET.get('new') == '1',
        'connections': project.db_connections.select_related('environment'),
        'environments': project.api_environments.all(),
        'db_types_json': json.dumps({k: {'label': v['label'], 'port': v['port'], 'dbLabel': v['db_label'],
                                         'cats': v['cats'], 'color': v['color'], 'abbr': v['abbr'],
                                         'file': v['file'], 'native': v['native']} for k, v in DB_TYPES.items()}),
        'specs_json': json.dumps({k: spec_for(k, v['db_label']) for k, v in DB_TYPES.items()}).replace('<', '\\u003c'),
        'edit_json': json.dumps({'host': edit.host, 'port': edit.port, 'database': edit.database,
                                 'username': edit.username, 'has_password': bool(edit.password),
                                 'opts': edit.options} if edit else {}).replace('<', '\\u003c'),
        'categories': CATEGORIES, 'start_type': edit.db_type if edit else '',
    })


@login_required
@require_POST
def db_test(request):
    """Test the values typed in the form (nothing is saved). A blank password uses the saved one of that connection."""
    p = request.POST
    password = p.get('password', '')
    conn = DbConnection.objects.filter(pk=p.get('id') or 0).first()
    if not password and conn:
        password = conn.password
    ok, message = test_connection(p.get('db_type', ''), p.get('host', '').strip(), _port(p.get('port'), p.get('db_type')),
                                  p.get('database', '').strip(), p.get('username', '').strip(), password,
                                  _options(p, spec_for(p.get('db_type', ''), '')))
    if conn:
        conn.last_status, conn.last_message, conn.last_tested_at = ('ok' if ok else 'failed'), message[:500], timezone.now()
        conn.save(update_fields=['last_status', 'last_message', 'last_tested_at'])
    return JsonResponse({'ok': ok, 'message': message})


@login_required
@require_POST
def db_delete(request, conn_id):
    conn = get_object_or_404(DbConnection, pk=conn_id)
    project_id, name = conn.project_id, conn.name
    conn.delete()
    messages.success(request, f'Database connection "{name}" deleted.')
    return redirect(f"{reverse('db_config')}?project={project_id}")
