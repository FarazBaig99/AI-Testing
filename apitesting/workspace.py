"""API Testing workspace (Postman-style): pick projects + environments, browse their APIs, build collections,
send requests and read the response."""
import csv
import io
import json
import re
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, Max
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from projects.models import Project

from . import auth, autofill, jwtgen, learn, lov, rmq, runner, scripting
from .parsers import is_empty_body
from .models import (BODY_MODES, RAW_LANGUAGES, ApiCollection, ApiEntityPool, ApiGlobals, ApiLov, ApiLovDateFormat,
                     ApiLovUsedValue, ApiParamType, ApiTestCase, AuthProfile, ProjectVariables, CollectionFolder,
                     CollectionRequest, Environment, RequestRun, SavedJwtConfig)

RUN_HISTORY_KEEP = 20           # how many past runs to keep per saved request / synced API

SESSION_KEY = 'api_ws'
METHODS = [m for m, _ in ApiTestCase.METHOD_CHOICES]
SPEC_FIELDS = ['method', 'url', 'params', 'headers', 'auth', 'body_mode', 'raw_language', 'body', 'form_data',
               'urlencoded', 'graphql_query', 'graphql_variables', 'verify_ssl', 'expected_status',
               'pre_request_script', 'test_script']
SCRIPT_LIMIT = 100000


# ---------- selection (projects + environments, kept in the session) ----------

def get_selection(request):
    """{project_id: [env_id, ...]} of what the workspace shows."""
    raw = request.session.get(SESSION_KEY) or {}
    return {int(p): [int(e) for e in envs] for p, envs in raw.items()}


def set_selection(request, selection):
    request.session[SESSION_KEY] = {str(p): envs for p, envs in selection.items()}


def _change_selection(request):
    selection = get_selection(request)
    action = request.POST.get('action')
    project = Project.objects.filter(pk=request.POST.get('project') or 0).first()
    if project is None:
        return
    if action == 'add_project':
        first = project.api_environments.first()
        selection.setdefault(project.pk, [first.pk] if first else [])
    elif action == 'remove_project':
        selection.pop(project.pk, None)
    elif action == 'toggle_env':
        env = project.api_environments.filter(pk=request.POST.get('env') or 0).first()
        if env:
            envs = selection.setdefault(project.pk, [])
            envs.remove(env.pk) if env.pk in envs else envs.append(env.pk)
    set_selection(request, selection)


# ---------- spec <-> models ----------

def _kv(mapping, enabled=None):
    return [{'key': k, 'value': '' if v is None else str(v), 'enabled': enabled(v) if enabled else True}
            for k, v in (mapping or {}).items()]


def _body_from_case(case):
    """body_mode, raw_language, body, form_data, urlencoded for a synced API."""
    ct = (case.content_type or case.headers.get('Content-Type', '')).lower()
    body = case.body or ''
    try:
        parsed = json.loads(body) if body.strip() else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and 'x-www-form-urlencoded' in ct:
        return 'urlencoded', 'json', '', [], _kv(parsed)
    if isinstance(parsed, dict) and 'multipart' in ct:
        return 'form-data', 'json', '', [dict(r, type='text') for r in _kv(parsed)], []
    if not body.strip():
        return 'none', 'json', '', [], []
    language = runner.guess_language(ct, body)
    language = language if language in RAW_TYPES_KEYS else 'text'
    if case.method in runner.NO_BODY_METHODS and is_empty_body(body):
        # GET / HEAD: no body by default; the template stays ready under "raw"
        return 'none', language, body, [], []
    return 'raw', language, body, [], []


RAW_TYPES_KEYS = {k for k, _ in RAW_LANGUAGES}


def case_spec(case):
    """The builder's spec of a synced API: what Save stored on it, else the values from the sync."""
    params = _kv(case.query_params, enabled=lambda v: v not in ('', None))
    query = '&'.join(f"{p['key']}={p['value']}" for p in params if p['enabled'])
    mode, language, body, form_data, urlencoded = _body_from_case(case)
    headers = [h for h in _kv(case.headers)
               if not (mode in ('form-data', 'urlencoded') and h['key'].lower() == 'content-type')]
    spec = {
        'kind': 'case', 'case': case.pk, 'item': None, 'name': case.name, 'saved': bool(case.spec),
        'project': case.project_id, 'project_name': case.project.name,
        'environment': case.environment_id, 'environment_name': case.environment.name if case.environment else '',
        'base_url': case.environment.base_url if case.environment else '',
        'method': case.method, 'url': case.url + (f'?{query}' if query else ''),
        'params': params, 'headers': headers, 'auth': {'type': 'none'},
        'body_mode': mode, 'raw_language': language, 'body': body, 'form_data': form_data,
        'urlencoded': urlencoded, 'graphql_query': '', 'graphql_variables': '', 'verify_ssl': True,
        'expected_status': case.expected_status, 'pre_request_script': '', 'test_script': '',
    }
    if case.spec:
        spec.update({f: case.spec[f] for f in SPEC_FIELDS if f in case.spec})
    return spec


def item_spec(item):
    spec = {f: getattr(item, f) for f in SPEC_FIELDS}
    spec.update({
        'kind': 'item', 'item': item.pk, 'case': item.source_id, 'name': item.name,
        'collection': item.collection_id, 'collection_name': item.collection.name,
        'project': item.project_id, 'project_name': item.project.name if item.project else '',
        'environment': item.environment_id, 'environment_name': item.environment.name if item.environment else '',
        'base_url': item.environment.base_url if item.environment else '',
    })
    return spec


def _clean_rows(value, file_rows=False):
    out = []
    for r in value if isinstance(value, list) else []:
        if not isinstance(r, dict) or not (str(r.get('key', '')).strip() or str(r.get('value', '')).strip()):
            continue
        row = {'key': str(r.get('key', '')), 'value': str(r.get('value', '')), 'enabled': bool(r.get('enabled', True))}
        if file_rows:
            row['type'] = 'file' if r.get('type') == 'file' else 'text'
            if row['type'] == 'file':
                row['value'] = ''      # files are chosen again at send time, never stored
        out.append(row)
    return out


def clean_spec(data):
    """Validate a spec posted by the page."""
    method = str(data.get('method') or 'GET').upper()
    auth = data.get('auth') if isinstance(data.get('auth'), dict) else {}
    auth_type = auth.get('type') if auth.get('type') in ('none', 'bearer', 'basic', 'apikey') else 'none'
    return {
        'method': method if method in METHODS else 'GET',
        'url': str(data.get('url') or '')[:2000],
        'params': _clean_rows(data.get('params')),
        'headers': _clean_rows(data.get('headers')),
        'auth': {'type': auth_type, **{k: str(auth.get(k, '')) for k in
                                         ('token', 'username', 'password', 'key', 'value', 'add_to') if k in auth},
                 # which of the environment's logins the request is sent with ('' = default, 'none' = no login)
                 **({'profile': str(auth['profile'])[:100]} if auth.get('profile') else {})},
        'body_mode': data.get('body_mode') if data.get('body_mode') in dict(BODY_MODES) else 'none',
        'raw_language': data.get('raw_language') if data.get('raw_language') in RAW_TYPES_KEYS else 'json',
        'body': str(data.get('body') or ''),
        'form_data': _clean_rows(data.get('form_data'), file_rows=True),
        'urlencoded': _clean_rows(data.get('urlencoded')),
        'graphql_query': str(data.get('graphql_query') or ''),
        'graphql_variables': str(data.get('graphql_variables') or ''),
        'verify_ssl': bool(data.get('verify_ssl', True)),
        'expected_status': _status_code(data.get('expected_status')),
        'pre_request_script': str(data.get('pre_request_script') or '')[:SCRIPT_LIMIT],
        'test_script': str(data.get('test_script') or '')[:SCRIPT_LIMIT],
    }


def _status_code(value):
    try:
        code = int(value)
    except (TypeError, ValueError):
        return None
    return code if 100 <= code <= 599 else None


def _next_position(collection, folder=None):
    return (collection.requests.filter(folder=folder).aggregate(m=Max('position'))['m'] or 0) + 1


def _folder_of(request, collection):
    """The folder named in the POST (?folder=) when it belongs to the collection, else None (the root)."""
    return collection.folders.filter(pk=request.POST.get('folder') or 0).first()


def item_from_case(collection, case, position, folder=None):
    spec = case_spec(case)
    item = CollectionRequest(collection=collection, project=case.project, environment=case.environment, source=case,
                             name=case.name, position=position, folder=folder)
    for field in SPEC_FIELDS:
        setattr(item, field, spec[field])
    item.save()
    return item


def copy_folder_tree(folder, target, parent=None, name=None):
    """Copy a folder with its requests and subfolders into `target` collection under `parent`."""
    position = (target.folders.filter(parent=parent).aggregate(m=Max('position'))['m'] or 0) + 1
    new = CollectionFolder.objects.create(collection=target, parent=parent, name=(name or folder.name)[:200], position=position)
    for item in folder.requests.all():
        duplicate_item(item, target, item.position, new)
    for child in folder.children.all():
        copy_folder_tree(child, target, new)
    return new


def copy_collection_into(source, target):
    """Everything of `source` goes into a new folder named after it inside `target`."""
    position = (target.folders.filter(parent=None).aggregate(m=Max('position'))['m'] or 0) + 1
    box = CollectionFolder.objects.create(collection=target, parent=None, name=source.name[:200], position=position)
    for item in source.requests.filter(folder=None):
        duplicate_item(item, target, item.position, box)
    for folder in source.folders.filter(parent=None):
        copy_folder_tree(folder, target, box)
    return box


def _folder_and_children(folder):
    out, todo = [], [folder]
    while todo:
        f = todo.pop()
        out.append(f)
        todo.extend(f.children.all())
    return out


def _copy_name(name, limit):
    return (name[:limit - 5] + ' Copy') if len(name) + 5 > limit else name + ' Copy'


def duplicate_item(item, collection=None, position=None, folder=None):
    """Copy a saved request; by default right below the original in the same collection."""
    copy = CollectionRequest.objects.get(pk=item.pk)
    copy.pk = None
    copy.last_status = copy.last_ms = copy.last_run_at = None
    if collection is None:
        item.collection.requests.filter(folder=item.folder, position__gt=item.position).update(position=F('position') + 1)
        copy.name, copy.position = _copy_name(item.name, 600), item.position + 1
    else:
        copy.collection, copy.position = collection, position
        copy.folder = folder
    copy.save()
    return copy


def duplicate_collection(collection, user):
    copy = ApiCollection.objects.create(name=_copy_name(collection.name, 200), description=collection.description,
                                        variables=collection.variables, pre_request_script=collection.pre_request_script,
                                        test_script=collection.test_script, created_by=user)
    folder_map = {None: None}
    for f in collection.folders.order_by('id'):          # parents are created before their children
        folder_map[f.pk] = CollectionFolder.objects.create(collection=copy, parent=folder_map.get(f.parent_id),
                                                           name=f.name, position=f.position)
    for item in collection.requests.all():
        duplicate_item(item, copy, item.position, folder_map.get(item.folder_id))
    return copy


def move_item(item, target, before=None, folder=None):
    """Put a request into `target` collection / `folder` just above `before` (or at the end) and renumber."""
    rows = list(target.requests.filter(folder=folder).exclude(pk=item.pk))
    index = rows.index(before) if before in rows else len(rows)
    rows.insert(index, item)
    item.collection, item.folder = target, folder
    for i, row in enumerate(rows, 1):
        row.position = i
    CollectionRequest.objects.bulk_update(rows, ['collection', 'folder', 'position'])


def _environment(env_id):
    return Environment.objects.select_related('project').filter(pk=env_id or 0).first()


# ---------- pages ----------

@login_required
def api_workspace(request):
    if request.method == 'POST':
        action = request.POST.get('action')
        if action in ('add_project', 'remove_project', 'toggle_env'):
            _change_selection(request)
        elif action == 'new_collection':
            name = request.POST.get('name', '').strip()
            if name:
                c = ApiCollection.objects.create(name=name[:200], created_by=request.user)
                messages.success(request, f'Collection "{c.name}" created. Open an API and press Save to add it.')
                return redirect(f"{reverse('api_workspace')}?tab=collections&open={c.pk}")
            messages.error(request, 'Give the collection a name.')
            return redirect(f"{reverse('api_workspace')}?tab=collections")
        elif action == 'rename_collection':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            name = request.POST.get('name', '').strip()
            if name:
                c.name = name[:200]
                c.save(update_fields=['name'])
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={c.pk}")
        elif action == 'delete_collection':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            c.delete()
            messages.success(request, f'Collection "{c.name}" deleted.')
            return redirect(f"{reverse('api_workspace')}?tab=collections")
        elif action == 'add_request':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            folder = _folder_of(request, c)
            env = None   # a new request adopts the selected environment when there is exactly one, so its baseUrl and logins work
            env_ids = {e for envs in get_selection(request).values() for e in envs}
            if len(env_ids) == 1:
                env = Environment.objects.filter(pk=next(iter(env_ids))).select_related('project').first()
            item = CollectionRequest.objects.create(
                collection=c, folder=folder, name='New Request', method='GET', url='',
                position=_next_position(c, folder),
                environment=env, project=(env.project if env else None))
            return redirect(f"{reverse('api_workspace')}?item={item.pk}")
        elif action == 'new_folder':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            parent = c.folders.filter(pk=request.POST.get('parent') or 0).first()
            name = request.POST.get('name', '').strip()[:200]
            if name:
                position = (c.folders.filter(parent=parent).aggregate(m=Max('position'))['m'] or 0) + 1
                CollectionFolder.objects.create(collection=c, parent=parent, name=name, position=position)
            else:
                messages.error(request, 'Give the folder a name.')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={c.pk}")
        elif action == 'duplicate_folder':
            f = get_object_or_404(CollectionFolder, pk=request.POST.get('folder'))
            copy = copy_folder_tree(f, f.collection, f.parent, _copy_name(f.name, 200))
            messages.success(request, f'Folder "{f.name}" duplicated as "{copy.name}".')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={f.collection_id}")
        elif action == 'copy_folder':
            f = get_object_or_404(CollectionFolder, pk=request.POST.get('folder'))
            target = get_object_or_404(ApiCollection, pk=request.POST.get('target'))
            copy_folder_tree(f, target)
            messages.success(request, f'Folder "{f.name}" copied into "{target.name}".')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={target.pk}")
        elif action == 'copy_collection':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            target = get_object_or_404(ApiCollection, pk=request.POST.get('target'))
            if target == c:
                messages.error(request, 'Choose another collection to copy into (use Duplicate for a full copy).')
            else:
                copy_collection_into(c, target)
                messages.success(request, f'"{c.name}" copied into "{target.name}" as a folder.')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={target.pk}")
        elif action == 'delete_folder':
            f = get_object_or_404(CollectionFolder, pk=request.POST.get('folder'))
            count = CollectionRequest.objects.filter(collection=f.collection, folder__in=_folder_and_children(f)).count()
            f.delete()
            messages.success(request, f'Folder "{f.name}" and its {count} request{"s" if count != 1 else ""} deleted.')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={f.collection_id}")
        elif action == 'add_apis':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            folder = _folder_of(request, c)
            ids = [int(x) for x in request.POST.get('cases', '').split(',') if x.strip().isdigit()]
            cases = ApiTestCase.objects.select_related('project', 'environment').in_bulk(ids)
            position = _next_position(c, folder)
            added = 0
            for case_id in ids:          # keep the order the APIs were picked in
                if case_id in cases:
                    item_from_case(c, cases[case_id], position + added, folder)
                    added += 1
            if added:
                messages.success(request, f'{added} API{"s" if added > 1 else ""} added to "{c.name}" in the order you picked.')
            else:
                messages.error(request, 'Pick at least one API.')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={c.pk}")
        elif action == 'gen_tests_item':
            item = get_object_or_404(CollectionRequest, pk=request.POST.get('item'))
            folder, n = generate_tests_for_item(item)
            messages.success(request, f'Generated {n} test{"s" if n != 1 else ""} for "{item.name}" in folder "{folder.name}".')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={item.collection_id}")
        elif action == 'gen_tests_collection':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            folder, n = generate_tests_for_collection(c)
            if folder is None:
                messages.warning(request, f'"{c.name}" has no requests to generate tests from.')
            else:
                messages.success(request, f'Generated {n} test{"s" if n != 1 else ""} across "{c.name}" in the "Generated tests" folder.')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={c.pk}")
        elif action == 'duplicate_item':
            item = get_object_or_404(CollectionRequest, pk=request.POST.get('item'))
            copy = duplicate_item(item)
            messages.success(request, f'"{item.name}" duplicated.')
            return redirect(f"{reverse('api_workspace')}?item={copy.pk}")
        elif action == 'duplicate_collection':
            c = get_object_or_404(ApiCollection, pk=request.POST.get('collection'))
            copy = duplicate_collection(c, request.user)
            messages.success(request, f'Collection "{c.name}" duplicated as "{copy.name}".')
            return redirect(f"{reverse('api_workspace')}?open={copy.pk}")
        elif action == 'delete_item':
            item = get_object_or_404(CollectionRequest, pk=request.POST.get('item'))
            collection_id = item.collection_id
            item.delete()
            messages.success(request, f'"{item.name}" removed from {item.collection.name}.')
            return redirect(f"{reverse('api_workspace')}?tab=collections&open={collection_id}")
        return redirect('api_workspace')

    selection = get_selection(request)
    projects = Project.objects.filter(pk__in=selection).prefetch_related('api_environments')
    groups, selected = [], []
    for project in projects:
        envs = list(project.api_environments.all())
        chosen = [e for e in envs if e.pk in selection[project.pk]]
        selected.append({'project': project, 'envs': [{'env': e, 'on': e in chosen} for e in envs]})
        for env in chosen:
            cases = (ApiTestCase.objects.filter(environment=env).select_related('folder')
                     .only('id', 'name', 'method', 'path', 'folder__name').order_by('folder__name', 'id'))
            folders = {}
            for case in cases:
                folders.setdefault(case.folder.name, []).append(case)
            groups.append({'project': project, 'env': env, 'count': len(cases),
                           'folders': [{'name': n, 'cases': c} for n, c in folders.items()]})
    collections = list(ApiCollection.objects.prefetch_related('requests', 'folders'))
    for c in collections:
        c.tree_ = c.tree()
    ws_envs = Environment.objects.filter(project_id__in=selection).select_related('project').order_by(
        'project__name', 'name')
    return render(request, 'apitesting/workspace.html', {
        'selected': selected, 'groups': groups, 'collections': collections,
        'auth_profiles_json': json.dumps(_profiles_by_env(ws_envs)),
        'environments_json': json.dumps([
            {'id': str(e.pk), 'name': e.name, 'project': e.project_id,
             'project_name': e.project.name, 'base_url': e.base_url} for e in ws_envs]),
        'other_projects': Project.objects.exclude(pk__in=selection).order_by('name'),
        'methods': METHODS, 'body_modes': BODY_MODES, 'raw_languages': RAW_LANGUAGES,
        'date_formats': json.dumps(_date_formats()),
        'timezones': json.dumps(lov.timezone_choices()),
        'local_zone': str(lov.local_zone()),
        'open_case': request.GET.get('case', ''), 'open_item': request.GET.get('item', ''),
        'open_collection': request.GET.get('open', ''),
        'tab': 'collections' if request.GET.get('item') or request.GET.get('open') else request.GET.get('tab', 'apis'),
    })


@login_required
def api_ws_request(request):
    """The spec of a synced API (?case=) or a saved collection request (?item=) for the builder."""
    if request.GET.get('item'):
        item = get_object_or_404(CollectionRequest.objects.select_related('collection', 'project', 'environment'),
                                 pk=request.GET['item'])
        return JsonResponse(item_spec(item))
    case = get_object_or_404(ApiTestCase.objects.select_related('project', 'environment'), pk=request.GET.get('case'))
    return JsonResponse(case_spec(case))


@login_required
@require_POST
def api_ws_send(request, opener=None, login_opener=None):
    try:
        data = json.loads(request.POST.get('spec') or '{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    spec = clean_spec(data)
    env = _environment(data.get('environment'))
    item = CollectionRequest.objects.select_related('collection').filter(pk=data.get('item') or 0).first()
    case = ApiTestCase.objects.filter(pk=data.get('case') or 0).first()
    collection = item.collection if item else None
    scopes = scripting.load_scopes(env, collection)
    with scripting.ScriptEngine() as engine:       # Node only starts when the request has scripts
        out = scripting.execute(
            spec, env, scopes, engine, collection, files=request.FILES,
            send=auth.sender(opener=opener, login_opener=login_opener),
            info={'requestName': item.name if item else data.get('name', ''), 'requestId': str(item.pk if item else '')})
    scripting.save_scopes(scopes, env, collection)
    result = out['result']
    if item and result.get('ok'):
        item.last_status, item.last_ms, item.last_run_at = result['status'], result['ms'], timezone.now()
        item.save(update_fields=['last_status', 'last_ms', 'last_run_at'])
    from . import diagnosis
    has_login = bool(env) and any(p.is_active for p in env.auth_profiles.all())
    diag = diagnosis.diagnose(spec, result, env, has_login=has_login, picked=auth.choice_of(spec),
                              tests=out['tests'], errors=out['errors'])
    _save_request_run(item, case, env, data, spec, result, out, diag)
    learn.observe(spec, result)                 # the understanding brain learns from this send
    return JsonResponse(dict(result, tests=out['tests'], console=out['console'], script_errors=out['errors'],
                             lov=out.get('lov', {}), diagnosis=diag))


def _save_request_run(item, case, env, data, spec, result, out, diag):
    """Keep a snapshot of this send so the builder's Run history can reopen it. Only for a saved request or a
    synced API (ad-hoc sends have nothing to attach to); the oldest runs beyond RUN_HISTORY_KEEP are pruned."""
    if not item and not case:
        return
    resp = {k: result.get(k) for k in ('status', 'reason', 'headers', 'body', 'login', 'auth', 'truncated',
                                        'language', 'size', 'ms', 'ok', 'auth_hint')}
    try:
        run = RequestRun.objects.create(
            item=item, case=case, environment=env,
            name=(item.name if item else (case.name if case else data.get('name', ''))) or 'Request',
            spec=spec, ok=bool(result.get('ok')), status_code=result.get('status'),
            reason=(result.get('reason') or '')[:200], ms=result.get('ms'), size=result.get('size'),
            response=resp, tests=out.get('tests', []), console=out.get('console', []),
            diagnosis=diag or {}, error=(result.get('error') or '')[:5000])
        rmq.save_watch(result.get('rmq'), request_run=run)
        keep_ids = list(RequestRun.objects.filter(item=item, case=case)
                        .values_list('pk', flat=True)[:RUN_HISTORY_KEEP])
        RequestRun.objects.filter(item=item, case=case).exclude(pk__in=keep_ids).delete()
    except Exception:
        pass        # a send must never fail because history could not be written


@login_required
@require_POST
def api_ws_brain(request):
    """The understanding brain's training panel:
    {action:'load', names:[...]}        -> what the brain knows about these parameters + the pools it has
    {action:'import', text, filename}   -> parse a document and merge what it describes into the brain
    {action:'save', params:[...]}       -> store manual edits for these parameters."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    action = data.get('action')
    if action == 'load':
        names = [str(n) for n in (data.get('names') or []) if n][:300]
        pools = [{'entity': e.entity, 'count': len(e.values or []), 'source': e.source_url}
                 for e in ApiEntityPool.objects.all()]
        return JsonResponse({'ok': True, 'params': learn.known_params(names), 'pools': pools, 'types': autofill.TYPES})
    if action == 'import':
        params = learn.extract_params(str(data.get('text') or ''), str(data.get('filename') or ''))
        if not params:
            return JsonResponse({'ok': False, 'error': 'Could not read any parameters from that document. Use an '
                                 'OpenAPI / Swagger spec, a JSON Schema, an example JSON body, or a CSV '
                                 '(columns: name, type, max_length).'})
        n = learn.apply_params(params, source='document')
        return JsonResponse({'ok': True, 'imported': n, 'params': [dict(name=k, **v) for k, v in params.items()]})
    if action == 'save':
        clean = {}
        for r in (data.get('params') or []):
            if not isinstance(r, dict):
                continue
            name = str(r.get('name') or '').strip()
            if not name:
                continue
            info = {}
            if r.get('data_type') in autofill.TYPE_KEYS:
                info['data_type'] = r['data_type']
            for k in ('min_len', 'max_len'):
                if str(r.get(k, '')).strip() not in ('', 'None', 'null'):
                    try:
                        info[k] = int(r[k])
                    except (TypeError, ValueError):
                        pass
            if r.get('charset'):
                info['charset'] = r['charset']
            if r.get('required') is not None:
                info['required'] = bool(r['required'])
            if r.get('samples'):
                s = r['samples']
                info['samples'] = s if isinstance(s, list) else [x.strip() for x in str(s).split(',') if x.strip()]
            clean[name] = info
        return JsonResponse({'ok': True, 'saved': learn.apply_params(clean, source='manual')})
    return JsonResponse({'ok': False, 'error': 'Unknown action.'}, status=400)


@login_required
def api_ws_runs(request):
    """GET ?item= or ?case= -> the recent run snapshots for that request (most recent first)."""
    item_id, case_id = request.GET.get('item'), request.GET.get('case')
    qs = RequestRun.objects.filter(item_id=item_id) if item_id else \
        RequestRun.objects.filter(case_id=case_id) if case_id else RequestRun.objects.none()
    runs = [{'id': r.pk, 'when': timezone.localtime(r.created_at).strftime('%d %b %Y, %H:%M:%S'),
             'ok': r.ok, 'status': r.status_code, 'reason': r.reason, 'ms': r.ms,
             'error': bool(r.error), 'method': (r.spec or {}).get('method', '')}
            for r in qs[:RUN_HISTORY_KEEP]]
    return JsonResponse({'runs': runs})


@login_required
def api_ws_run(request, run_id):
    """GET -> one run's full request + response snapshot; POST (action=delete) removes it."""
    r = get_object_or_404(RequestRun, pk=run_id)
    if request.method == 'POST':
        r.delete()
        return JsonResponse({'ok': True})
    return JsonResponse({
        'id': r.pk, 'name': r.name, 'when': timezone.localtime(r.created_at).strftime('%d %b %Y, %H:%M:%S'),
        'environment': r.environment_id, 'spec': r.spec, 'ok': r.ok, 'status': r.status_code,
        'reason': r.reason, 'ms': r.ms, 'size': r.size, 'response': r.response,
        'tests': r.tests, 'console': r.console, 'diagnosis': r.diagnosis, 'error': r.error})


# ---------- variables and collection settings ----------

def clean_variable_rows(rows):
    out = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and str(r.get('key', '')).strip():
            out.append({'key': str(r['key']).strip()[:200], 'value': str(r.get('value', ''))[:10000],
                        'enabled': bool(r.get('enabled', True))})
    return out


# ---------- environment logins (Keycloak) and the cookie jar ----------

def _profile_brief(profile):
    return {'id': profile.pk, 'name': profile.name, 'is_default': profile.is_default, 'kind': profile.kind,
            'active': profile.is_active, 'last_status': profile.last_status}


def _profiles_by_env(envs):
    """{environment id: [login, ...]} for the request builder's Login menu."""
    out = {str(e.pk): [] for e in envs}
    for p in AuthProfile.objects.filter(environment__in=envs):
        out[str(p.environment_id)].append(_profile_brief(p))
    return out


def _profile_json(env, profile):
    out = {'environment': env.pk, 'name': env.name, 'project': env.project.name, 'base_url': env.base_url,
           'profiles': [_profile_brief(p) for p in AuthProfile.objects.filter(environment=env)], 'profile': None}
    if profile is not None:
        out['profile'] = {
            'id': profile.pk, 'login_name': profile.name, 'is_default': profile.is_default,
            'kind': profile.kind, 'login_url': profile.login_url, 'username': profile.username,
            'has_password': bool(profile.password), 'check_url': profile.check_url,
            'auto_relogin': profile.auto_relogin, 'verify_ssl': profile.verify_ssl,
            'last_status': profile.last_status, 'last_message': profile.last_message,
            'last_login_at': timezone.localtime(profile.last_login_at).strftime('%d %b %Y, %H:%M:%S')
            if profile.last_login_at else ''}
    return out


def _when(dt):
    return timezone.localtime(dt).strftime('%d %b %Y, %H:%M:%S') if dt else ''


def _overview(request):
    """The projects and environments the workspace shows (the top-bar selection), and the logins of those
    environments, for the Auth & Cookies dialog."""
    selection = get_selection(request)
    env_ids = {e for envs in selection.values() for e in envs}
    projects = []
    for project in Project.objects.filter(pk__in=selection).prefetch_related('api_environments').order_by('name'):
        envs = [e for e in project.api_environments.all() if e.pk in env_ids]
        projects.append({'id': project.pk, 'name': project.name,   # a project without a selected environment is listed too
                         'environments': [{'id': e.pk, 'name': e.name, 'base_url': e.base_url} for e in envs]})
    logins = [dict(_profile_brief(pr), environment=pr.environment_id, environment_name=pr.environment.name,
                   project=pr.environment.project_id, project_name=pr.environment.project.name,
                   username=pr.username, last_message=pr.last_message, last_login_at=_when(pr.last_login_at))
              for pr in AuthProfile.objects.filter(environment_id__in=env_ids).select_related('environment__project')
              .order_by('environment__project__name', 'environment__name', '-is_default', 'name')]
    return {'projects': projects, 'logins': logins}


def _make_default(profile):
    AuthProfile.objects.filter(environment=profile.environment).exclude(pk=profile.pk).update(is_default=False)
    if not profile.is_default:
        profile.is_default = True
        profile.save(update_fields=['is_default'])


@login_required
def api_ws_auth(request, login_opener=None):
    """GET without parameters: all logins + projects with environments (the dialog's list). GET ?environment=
    [&profile=]: one login to edit.

    POST actions: test (try the login, save nothing), save (without `profile` it creates a new login, so an
    environment can have "Application client", "Backoffice client"...), login (save and log in), login_now (log
    in with the saved settings), delete, set_default.
    """
    if request.method == 'POST':
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
        env = get_object_or_404(Environment.objects.select_related('project'), pk=data.get('environment') or 0)
    else:
        data = request.GET
        if not data.get('environment'):
            return JsonResponse(_overview(request))
        env = get_object_or_404(Environment.objects.select_related('project'), pk=data.get('environment'))
    profiles = AuthProfile.objects.filter(environment=env)
    profile = profiles.filter(pk=data.get('profile') or 0).first()
    if request.method == 'GET':
        if profile is None and not data.get('profile'):
            profile = profiles.first()           # ordering: the default first
        return JsonResponse(_profile_json(env, profile))

    action = data.get('action') or 'save'
    if action in ('delete', 'set_default', 'login_now'):
        if profile is None:
            return JsonResponse({'ok': False, 'error': 'This login no longer exists.'})
        if action == 'delete':
            name, was_default = profile.name, profile.is_default
            profile.delete()
            if was_default and profiles.exists():
                _make_default(profiles.first())
            return JsonResponse(dict(_profile_json(env, profiles.first()), ok=True, message=f'Login "{name}" deleted.',
                                     **_overview(request)))
        if action == 'login_now':
            if not profile.is_active:
                return JsonResponse({'ok': False, 'error': f'"{profile.name}" has no Keycloak login set up yet. Edit it first.'})
            ok, message = auth.login(profile, opener=login_opener)
            profile.refresh_from_db()
            return JsonResponse(dict(_profile_json(env, profile), ok=ok, **({'message': message} if ok else {'error': message}),
                                     **_overview(request)))
        _make_default(profile)
        return JsonResponse(dict(_profile_json(env, profile), ok=True, message=f'"{profile.name}" is now the default login.',
                                 **_overview(request)))

    if profile is None:
        if data.get('profile'):
            return JsonResponse({'ok': False, 'error': 'This login no longer exists. Reopen Auth & Cookies.'})
        profile = AuthProfile(environment=env)
    name = str(data.get('name') or '').strip()[:100] or profile.name or 'Default'
    if profiles.exclude(pk=profile.pk).filter(name__iexact=name).exists():
        return JsonResponse({'ok': False, 'error': f'{env.project.name} · {env.name} already has a login named "{name}".',
                             'fields': ['name']})
    kind = data.get('kind') if data.get('kind') in dict(AuthProfile.KINDS) else 'none'
    if kind == 'keycloak':
        has_password = data.get('password') or (profile.password and not data.get('clear_password'))
        missing = [field for field, present in (('Username', str(data.get('username') or '').strip()),
                                                ('Password', has_password)) if not present]
        if missing:
            verb = 'is' if len(missing) == 1 else 'are'
            return JsonResponse({'ok': False, 'error': f'{" and ".join(missing)} {verb} required.',
                                 'fields': [m.lower() for m in missing]})
    if action == 'test':                         # try it with a throw-away profile: nothing is saved
        if kind != 'keycloak':
            return JsonResponse({'ok': False, 'error': 'Choose "Keycloak / OpenID Connect login" to test a login.'})
        probe = AuthProfile(environment=env, kind=kind, login_url=str(data.get('login_url') or '{{baseUrl}}/login').strip(),
                            username=str(data.get('username') or '').strip(),
                            password=str(data.get('password') or profile.password or ''),
                            check_url=str(data.get('check_url') or '').strip(), verify_ssl=bool(data.get('verify_ssl', True)))
        ok, message = auth.test_login(probe, login_opener)
        return JsonResponse({'ok': ok, 'tested': True, **({'message': message} if ok else {'error': message})})
    profile.name = name
    profile.kind = kind
    profile.login_url = str(data.get('login_url') or '{{baseUrl}}/login').strip()[:1000]
    profile.username = str(data.get('username') or '').strip()[:255]
    if data.get('password'):                     # empty keeps the saved password
        profile.password = str(data['password'])[:255]
    if data.get('clear_password'):
        profile.password = ''
    profile.check_url = str(data.get('check_url') or '').strip()[:1000]
    profile.auto_relogin = bool(data.get('auto_relogin', True))
    profile.verify_ssl = bool(data.get('verify_ssl', True))
    # the first login of an environment is its default; "Default" ticked moves the default here
    profile.is_default = profile.is_default or bool(data.get('is_default')) or not profiles.exclude(pk=profile.pk).exists()
    profile.save()
    if data.get('is_default') or profile.is_default:
        _make_default(profile)
    result = {'ok': True, 'saved': True}
    if action == 'login':
        if profile.kind != 'keycloak':
            result = {'ok': False, 'error': 'Choose "Keycloak / OpenID Connect login" first.'}
        else:
            ok, message = auth.login(profile, opener=login_opener)
            result = {'ok': ok, 'message': message} if ok else {'ok': False, 'error': message}
    profile.refresh_from_db()
    return JsonResponse(dict(_profile_json(env, profile), **result, **_overview(request)))


@login_required
def api_ws_cookies(request):
    """The cookie jar: list (values shortened), add a cookie by hand, delete one, or clear a domain."""
    if request.method == 'POST':
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
        domain = str(data.get('domain') or '').strip().lower()
        domain = re.sub(r'^https?://', '', domain).split('/')[0].split(':')[0]
        action = data.get('action')
        profile = AuthProfile.objects.filter(pk=data.get('profile') or 0).first()   # a login's own cookies
        if not domain:
            return JsonResponse({'ok': False, 'error': 'Enter the domain, e.g. qa-app.acs.gov.pk'})
        if action == 'add':
            name = str(data.get('name') or '').strip()
            if not name:
                return JsonResponse({'ok': False, 'error': 'Enter the cookie name.'})
            auth.add_cookie(domain, name, str(data.get('value') or ''), str(data.get('path') or '/'),
                            bool(data.get('secure')))
        elif action == 'delete':
            auth.remove_cookies(domain, str(data.get('name') or ''), profile)
        elif action == 'clear':
            auth.remove_cookies(domain, profile=profile)
        else:
            return JsonResponse({'ok': False, 'error': 'Unknown action.'}, status=400)
    groups = auth.cookie_list()
    for g in groups:
        for ck in g['cookies']:
            v = ck['value']
            ck['value'] = v if len(v) <= 24 else f'{v[:12]}…{v[-6:]} ({len(v)} chars)'
            ck['expires'] = (datetime.fromtimestamp(ck['expires'], tz=timezone.get_current_timezone())
                             .strftime('%d %b %Y, %H:%M') if ck.get('expires') else 'Session')
    return JsonResponse({'ok': True, 'domains': groups})


@login_required
@require_POST
def api_ws_jwt_keygen(request):
    """'Generate a new key' button next to the Generate JWT tool: a fresh shared secret (HMAC) or key pair
    (RSA/EC), generated locally and never saved - the caller pastes it straight into the form above."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    alg = str(data.get('alg') or '')
    if alg not in jwtgen.ALGS:
        return JsonResponse({'ok': False, 'error': 'Choose an algorithm.'})
    try:
        return JsonResponse({'ok': True, **jwtgen.generate_key(alg)})
    except Exception as exc:        # noqa: BLE001 - must answer with a message, never a 500
        return JsonResponse({'ok': False, 'error': f'Could not generate a key: {exc}'})


@login_required
@require_POST
def api_ws_jwt(request):
    """Build and sign a JWT by hand (HMAC with a shared secret, or RSA/ECDSA with a pasted private key). Nothing is
    saved here; the token is only returned, and the caller may separately save it as a variable."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    alg = str(data.get('alg') or '')
    if alg not in jwtgen.ALGS:
        return JsonResponse({'ok': False, 'error': 'Choose an algorithm.'})
    extra = str(data.get('claims') or '').strip()
    claims = {}
    if extra:
        try:
            claims = json.loads(extra)
            if not isinstance(claims, dict):
                raise ValueError
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Extra claims must be a JSON object, e.g. {"role": "admin"}.'})
    now = int(timezone.now().timestamp())
    for key in ('sub', 'iss', 'aud'):
        v = str(data.get(key) or '').strip()
        if v:
            claims[key] = v
    if data.get('iat'):
        claims['iat'] = now
    for key, minutes_key in (('exp', 'exp_minutes'), ('nbf', 'nbf_minutes')):
        raw = data.get(minutes_key)
        if raw not in (None, ''):
            try:
                minutes = float(raw)
            except (TypeError, ValueError):
                return JsonResponse({'ok': False, 'error': f'"{minutes_key.replace("_", " ")}" must be a number.'})
            claims[key] = now + round(minutes * 60)
    header = {'kid': str(data.get('kid') or '').strip() or None}
    token, error = jwtgen.encode(header, claims, alg, secret=str(data.get('secret') or ''),
                                 private_key=str(data.get('private_key') or ''))
    if error:
        return JsonResponse({'ok': False, 'error': error})
    full_header = {'alg': alg, 'typ': 'JWT', **{k: v for k, v in header.items() if v}}
    return JsonResponse({'ok': True, 'token': token, 'header': json.dumps(full_header, indent=2),
                        'payload': json.dumps(claims, indent=2)})


def _jwt_config_json(c):
    return {'id': c.pk, 'project': c.project_id, 'project_name': c.project.name, 'name': c.name,
            'algorithm': c.algorithm, 'kid': c.kid, 'sub': c.sub, 'iss': c.iss, 'aud': c.aud,
            'exp_minutes': c.exp_minutes, 'nbf_minutes': c.nbf_minutes, 'include_iat': c.include_iat,
            'extra_claims': c.extra_claims, 'last_environment': c.last_environment_id,
            'last_environment_name': c.last_environment.name if c.last_environment else '',
            'last_scope': c.last_scope, 'updated_at': _when(c.updated_at)}


@login_required
def api_ws_jwt_saved(request):
    """The "Saved JWT" tab: remembered Generate JWT recipes - everything except the secret/private key, which
    (like the token itself) is never saved. GET lists configs for the projects in the current top-bar selection.
    POST action=save upserts by (project, name) - the Generate JWT tool calls this right after "Save variable"
    succeeds, so the recipe stays in sync with whatever was last generated and saved. POST action=delete removes
    one (it only forgets the recipe; the variable value already saved elsewhere is untouched)."""
    if request.method == 'GET':
        selection = get_selection(request)
        configs = SavedJwtConfig.objects.filter(project_id__in=selection).select_related('project', 'last_environment')
        return JsonResponse({'configs': [_jwt_config_json(c) for c in configs]})
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    if (data.get('action') or 'save') == 'delete':
        SavedJwtConfig.objects.filter(pk=data.get('id') or 0).delete()
        return JsonResponse({'ok': True})
    project = Project.objects.filter(pk=data.get('project') or 0).first()
    name = str(data.get('name') or '').strip()[:200]
    if not project or not name:
        return JsonResponse({'ok': False, 'error': 'A project and variable name are required.'})
    alg = str(data.get('alg') or '')
    if alg not in jwtgen.ALGS:
        return JsonResponse({'ok': False, 'error': 'Choose an algorithm.'})
    extra = str(data.get('claims') or '').strip() or '{}'
    try:
        if not isinstance(json.loads(extra), dict):
            raise ValueError
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Extra claims must be a JSON object.'})
    env = Environment.objects.filter(pk=data.get('environment') or 0).first()
    config, _created = SavedJwtConfig.objects.update_or_create(project=project, name=name, defaults={
        'algorithm': alg, 'kid': str(data.get('kid') or '').strip()[:200],
        'sub': str(data.get('sub') or '').strip()[:500], 'iss': str(data.get('iss') or '').strip()[:500],
        'aud': str(data.get('aud') or '').strip()[:500],
        'exp_minutes': str(data.get('exp_minutes') or '60').strip()[:20],
        'nbf_minutes': str(data.get('nbf_minutes') or '').strip()[:20],
        'include_iat': bool(data.get('iat')), 'extra_claims': extra,
        'last_environment': env, 'last_scope': str(data.get('scope') or '').strip()[:20],
    })
    return JsonResponse({'ok': True, 'config': _jwt_config_json(config)})


@login_required
def api_ws_resolve(request):
    """Variables a request can use, by scope, for the {{name}} hover in the request builder."""
    env = _environment(request.GET.get('environment'))
    collection = ApiCollection.objects.filter(pk=request.GET.get('collection') or 0).first()
    scopes = []
    if env:
        values = scripting.rows_to_dict(env.variables)
        for key, url in env.url_vars().items():
            values.setdefault(key, url)
        scopes.append({'scope': 'Environment', 'source': f'{env.project.name} · {env.name}', 'values': values})
    if collection:
        scopes.append({'scope': 'Collection', 'source': collection.name,
                       'values': scripting.rows_to_dict(collection.variables)})
    if env:
        scopes.append({'scope': 'Project', 'source': env.project.name,
                       'values': scripting.rows_to_dict(scripting.project_rows(env))})
    scopes.append({'scope': 'Global', 'source': 'Globals', 'values': scripting.rows_to_dict(ApiGlobals.load().variables)})
    reg = lov.Registry.load(env.project if env else None)
    scopes.append({'scope': 'LOV', 'source': 'LOV',
                   'values': {name: lov.example(l.produces, l.options, l.values, 1)[0] for name, l in reg.lovs.items()},
                   'kinds': {name: f"{dict(ApiLov.PRODUCES)[l.produces]} · {lov.summary(l.produces, lov.clean_options(l.produces, l.options))}"
                             for name, l in reg.lovs.items()},
                   'aliases': {name: l.name for name, l in reg.lovs.items() if name != l.name}})
    return JsonResponse({'scopes': scopes})


VARIABLE_NAME_RE = re.compile(r'^[\w.\-]{1,200}$')


def _scope_target(scope, pk, env=None):
    """(holder object, label) of a variable scope: the environment, its project, or the globals."""
    if scope == 'globals':
        return ApiGlobals.load(), 'Globals'
    if scope == 'environment':
        target = env or get_object_or_404(Environment, pk=pk or 0)
        return target, f'Environment {target.project.name} · {target.name}'
    if scope == 'project':
        project = env.project if env is not None else get_object_or_404(Project, pk=pk or 0)
        return ProjectVariables.for_project(project), f'Project {project.name}'
    return None, ''


@login_required
@require_POST
def api_ws_variable_set(request):
    """Save one value from a response as a variable: {scope: environment|project|globals, environment, key, value,
    overwrite}. Refuses a name that already exists in the chosen scope (or in another scope the request can
    see) unless `overwrite` is set, so duplicates are caught before they shadow each other."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    key = str(data.get('key') or '').strip()
    value = data.get('value')
    value = value if isinstance(value, str) else json.dumps(value)
    scope = str(data.get('scope') or '')
    env = _environment(data.get('environment'))
    if not VARIABLE_NAME_RE.match(key) or key.startswith('$'):
        return JsonResponse({'ok': False, 'error': 'Variable name: letters, digits, dot, dash or underscore only.'})
    if scope in ('environment', 'project') and env is None:
        return JsonResponse({'ok': False, 'error': 'This request has no environment; use a global variable.'})
    holder, label = _scope_target(scope, None, env)
    if holder is None:
        return JsonResponse({'ok': False, 'error': 'Unknown scope.'}, status=400)
    # where does this name already exist?
    found = []
    for other_scope in ('environment', 'project', 'globals'):
        if other_scope != 'globals' and env is None:
            continue
        other, other_label = _scope_target(other_scope, None, env)
        row = next((r for r in other.variables if r.get('key') == key), None)
        if row is not None:
            found.append({'scope': other_scope, 'label': other_label, 'value': str(row.get('value', ''))[:200],
                          'same': other_scope == scope})
    if key in lov.Registry.load().lovs:
        found.append({'scope': 'lov', 'label': 'LOV', 'value': 'generated on every send', 'same': False})
    if found and not data.get('overwrite'):
        same = [f for f in found if f['same']]
        msg = (f'"{key}" already exists in {same[0]["label"]} (value: {same[0]["value"] or "empty"}).' if same
               else f'"{key}" is already defined in ' + ', '.join(f['label'] for f in found) + '.')
        return JsonResponse({'ok': False, 'duplicate': True, 'found': found, 'error': msg})
    rows = list(holder.variables)
    row = next((r for r in rows if r.get('key') == key), None)
    if row is not None:
        row['value'], row['enabled'] = value[:10000], True
    else:
        rows.append({'key': key, 'value': value[:10000], 'enabled': True})
    holder.variables = rows
    holder.save(update_fields=['variables'])
    return JsonResponse({'ok': True, 'scope': scope, 'label': label, 'key': key, 'replaced': row is not None})


@login_required
@require_POST
def api_ws_lov_quick(request):
    """Create an LOV from the request builder (the autocomplete 'Create LOV' action). Reuses the LOV save,
    so the same validation and name-clash checks apply; returns the saved LOV brief or an error."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    return JsonResponse(_save_lov(request, data))


@login_required
@require_POST
def api_ws_autofill(request):
    """Fill a request's body fields with realistic random values.
    POST {fields: [{name, value, type?}, ...], save: bool} -> {ok, fields: [{name, type, value}, ...], types}.
    For each field the type is the one sent, else a type the user confirmed before (ApiParamType),
    else a type guessed from the parameter name and its current value. When `save` is true the chosen
    types are remembered, so the same parameter is filled the same way next time."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    fields = data.get('fields')
    if not isinstance(fields, list) or not fields:
        return JsonResponse({'ok': False, 'error': 'There are no fields to fill. Add a body first.'}, status=400)
    learned, intels = {}, {}
    for name, dtype, intel in ApiParamType.objects.values_list('name', 'data_type', 'intel'):
        learned[name], intels[name] = dtype, (intel or {})
    pools = {e.entity: e for e in ApiEntityPool.objects.all()}
    import random
    out, to_save = [], []
    for f in fields[:500]:
        if not isinstance(f, dict):
            continue
        name = str(f.get('name') or '')
        chosen = f.get('type') if f.get('type') in autofill.TYPE_KEYS else None
        intel = intels.get(name, {})
        # 1) a real id from the API that produces this kind of thing (cityId <- the cities API)
        pf = learn.pool_for_field(name, pools) if (chosen is None or chosen == 'reference') else None
        pick = random.choice(pf[1].values) if (pf and pf[1].values) else None
        if pick:
            entity, pool = pf
            src = f'from the {entity} API' + (f' · {pick["label"]}' if pick.get('label') else '')
            out.append({'name': name, 'type': 'reference', 'value': pick['id'], 'source': src})
            continue
        # 2) a value of the learned/guessed type, kept within the learned length
        dtype = chosen if (chosen and chosen != 'reference') else learned.get(name) or autofill.detect_type(name, f.get('value'))
        source = ''
        if intel.get('samples'):
            ln = intel.get('max_len')
            source = 'learned from your runs' + (f' ({intel.get("charset", "")}, up to {ln} chars)' if ln else '')
        elif learned.get(name):
            source = 'remembered type'
        out.append({'name': name, 'type': dtype, 'value': autofill.generate_value(dtype, intel), 'source': source})
        if data.get('save') and name and dtype != 'reference':
            to_save.append((name, dtype))
    for name, dtype in to_save:
        ApiParamType.objects.update_or_create(
            name=name, defaults={'data_type': dtype,
                                 'updated_by': request.user if request.user.is_authenticated else None})
    return JsonResponse({'ok': True, 'fields': out, 'types': autofill.TYPES})


@login_required
@require_POST
def api_ws_reorder_collections(request):
    """Save a new order for the collections after a drag: {order: [collection id, ...]}."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    order = [int(x) for x in data.get('order', []) if str(x).isdigit()]
    cols = {c.pk: c for c in ApiCollection.objects.filter(pk__in=order)}
    changed = []
    for pos, pk in enumerate(order, 1):
        c = cols.get(pk)
        if c and c.position != pos:
            c.position = pos
            changed.append(c)
    if changed:
        ApiCollection.objects.bulk_update(changed, ['position'])
    return JsonResponse({'ok': True})


@login_required
@require_POST
def api_ws_extract(request):
    """Save several response values as variables at once (the Extract variables dialog):
    {scope: environment|project|globals, environment, vars: [{key, value}, ...]}. Chosen names overwrite."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    scope = str(data.get('scope') or 'environment')
    env = _environment(data.get('environment'))
    if scope in ('environment', 'project') and env is None:
        return JsonResponse({'ok': False, 'error': 'This request has no environment; use the Global scope.'})
    holder, label = _scope_target(scope, None, env)
    if holder is None:
        return JsonResponse({'ok': False, 'error': 'Unknown scope.'}, status=400)
    rows = list(holder.variables)
    by_key = {r.get('key'): r for r in rows}
    saved, skipped = 0, []
    for item in (data.get('vars') or [])[:500]:
        key = str(item.get('key') or '').strip()
        if not VARIABLE_NAME_RE.match(key) or key.startswith('$'):
            skipped.append(key)
            continue
        value = item.get('value')
        value = (value if isinstance(value, str) else json.dumps(value))[:10000]
        if key in by_key:
            by_key[key]['value'], by_key[key]['enabled'] = value, True
        else:
            r = {'key': key, 'value': value, 'enabled': True}
            rows.append(r)
            by_key[key] = r
        saved += 1
    holder.variables = rows
    holder.save(update_fields=['variables'])
    return JsonResponse({'ok': True, 'saved': saved, 'label': label, 'skipped': skipped})


@login_required
def api_ws_variables(request):
    """Globals and the variables of the environments selected in the workspace."""
    if request.method == 'POST':
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
        rows = clean_variable_rows(data.get('rows'))
        if data.get('scope') == 'globals':
            g = ApiGlobals.load()
            g.variables = rows
            g.save(update_fields=['variables'])
        elif data.get('scope') == 'environment':
            env = get_object_or_404(Environment, pk=data.get('id') or 0)
            env.variables = rows
            env.save(update_fields=['variables'])
        elif data.get('scope') == 'project':
            pv = ProjectVariables.for_project(get_object_or_404(Project, pk=data.get('id') or 0))
            pv.variables = rows
            pv.save(update_fields=['variables'])
        else:
            return JsonResponse({'ok': False, 'error': 'Unknown scope.'}, status=400)
        return JsonResponse({'ok': True, 'rows': rows})
    selection = get_selection(request)
    envs = (Environment.objects.filter(project_id__in=selection).select_related('project')
            .order_by('project__name', 'created_at'))
    projects = Project.objects.filter(pk__in=selection).order_by('name')
    stored = {pv.project_id: pv.variables for pv in ProjectVariables.objects.filter(project__in=projects)}
    return JsonResponse({
        'globals': ApiGlobals.load().variables,
        'projects': [{'id': p.pk, 'name': p.name, 'variables': stored.get(p.pk, [])} for p in projects],
        'environments': [{'id': e.pk, 'name': e.name, 'project': e.project.name, 'base_url': e.base_url,
                          'variables': e.variables} for e in envs if e.pk in selection.get(e.project_id, [])],
    })


@login_required
def api_ws_collection_settings(request, collection_id):
    """Collection variables and the scripts that run around every request of the collection."""
    collection = get_object_or_404(ApiCollection, pk=collection_id)
    if request.method == 'POST':
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
        collection.variables = clean_variable_rows(data.get('variables'))
        collection.pre_request_script = str(data.get('pre_request_script') or '')[:SCRIPT_LIMIT]
        collection.test_script = str(data.get('test_script') or '')[:SCRIPT_LIMIT]
        collection.description = str(data.get('description') or '')[:5000]
        collection.save(update_fields=['variables', 'pre_request_script', 'test_script', 'description'])
        return JsonResponse({'ok': True})
    return JsonResponse({'id': collection.pk, 'name': collection.name, 'description': collection.description,
                         'variables': collection.variables, 'pre_request_script': collection.pre_request_script,
                         'test_script': collection.test_script})


@login_required
@require_POST
def api_ws_move(request):
    """Drag and drop: reorder a request, or move it into another collection."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    item = get_object_or_404(CollectionRequest, pk=data.get('item') or 0)
    target = get_object_or_404(ApiCollection, pk=data.get('collection') or 0)
    folder = target.folders.filter(pk=data.get('folder') or 0).first()
    before = target.requests.filter(pk=data.get('before') or 0, folder=folder).first()
    with transaction.atomic():
        move_item(item, target, before, folder)
    return JsonResponse({'ok': True, 'order': list(target.requests.filter(folder=folder).values_list('pk', flat=True))})


@login_required
@require_POST
def api_ws_rename(request):
    """Inline rename of a saved request or a collection."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    model, limit = {'collection': (ApiCollection, 200), 'folder': (CollectionFolder, 200)}.get(data.get('kind'), (CollectionRequest, 600))
    obj = get_object_or_404(model, pk=data.get('id') or 0)
    name = str(data.get('name') or '').strip()[:limit]
    if not name:
        return JsonResponse({'ok': False, 'error': 'Name cannot be empty.'})
    obj.name = name
    obj.save(update_fields=['name'])
    return JsonResponse({'ok': True, 'name': obj.name})


@login_required
@require_POST
def api_ws_save(request):
    """Update a saved request, or save the open request into a (new) collection."""
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    spec = clean_spec(data)
    name = str(data.get('name') or '').strip()[:600]
    item = CollectionRequest.objects.filter(pk=data.get('item') or 0).first() if not data.get('save_as') else None
    if item is None and data.get('case') and not (data.get('collection') or data.get('new_collection') or data.get('save_as')):
        # a synced API (APIs tab): Save keeps the values on the API itself
        case = get_object_or_404(ApiTestCase, pk=data.get('case'))
        case.spec = spec
        case.expected_status = spec['expected_status'] or case.expected_status
        case.save(update_fields=['spec', 'expected_status', 'updated_at'])
        return JsonResponse({'ok': True, 'case': case.pk, 'saved': True})
    if item is None:
        new_name = str(data.get('new_collection') or '').strip()
        if new_name:
            collection = ApiCollection.objects.create(name=new_name[:200], created_by=request.user)
        else:
            collection = ApiCollection.objects.filter(pk=data.get('collection') or 0).first()
        if collection is None:
            return JsonResponse({'ok': False, 'error': 'Choose a collection or type a new collection name.'})
        env = _environment(data.get('environment'))
        source = ApiTestCase.objects.filter(pk=data.get('case') or 0).first()
        position = _next_position(collection)
        item = CollectionRequest(collection=collection, environment=env, project=env.project if env else None,
                                 source=source, position=position)
    item.name = name or item.name or spec['url'] or 'New Request'
    for field, value in spec.items():
        setattr(item, field, value)
    item.save()
    return JsonResponse({'ok': True, 'item': item.pk, 'collection': item.collection_id,
                         'collection_name': item.collection.name})


# ---------- LOV categories (ATAS style) ----------

def _date_formats():
    """The formats library: built-in ones plus the ones added here, each with what it writes right now."""
    now = datetime.now(lov.local_zone())
    rows = [{'id': None, 'name': n, 'pattern': p, 'builtin': True, 'now': lov.format_pattern(now, p)}
            for n, p in lov.BUILTIN_DATE_FORMATS]
    rows += [{'id': f.pk, 'name': f.name, 'pattern': f.pattern, 'builtin': False, 'now': lov.format_pattern(now, f.pattern)}
             for f in ApiLovDateFormat.objects.all()]
    return rows


def _lov_brief(l, used=None):
    o = lov.clean_options(l.produces, l.options)
    return {'id': l.pk, 'name': l.name, 'aliases': lov.alias_list(l.aliases), 'description': l.description,
            'produces': l.produces, 'produces_label': dict(ApiLov.PRODUCES)[l.produces], 'options': o,
            'values': list(l.values or []), 'enabled': l.enabled, 'summary': lov.summary(l.produces, o),
            'examples': lov.example(l.produces, l.options, l.values, 3),
            'used': used if used is not None else l.used_values.count()}


def _lov_names_taken(names, exclude_pk=None):
    """Where any of these names / aliases already exists: another category, its aliases, or a variable."""
    taken = []
    names = set(names)
    for other in ApiLov.objects.exclude(pk=exclude_pk or 0):
        hits = names & ({other.name} | set(lov.alias_list(other.aliases)))
        if hits:
            taken.append(f'category {other.name} ({", ".join(sorted(hits))})')
    if any(r.get('key') in names for r in ApiGlobals.load().variables):
        taken.append('Globals')
    for pv in ProjectVariables.objects.select_related('project'):
        if any(r.get('key') in names for r in pv.variables):
            taken.append(f'project {pv.project.name}')
    for env in Environment.objects.select_related('project'):
        if any(r.get('key') in names for r in env.variables):
            taken.append(f'environment {env.project.name} · {env.name}')
    return taken


@login_required
def api_lov_page(request):
    """LOV Management: categories, the date formats library, used unique values, import."""
    return render(request, 'apitesting/lov.html', {
        'produces': [{'key': k, 'label': lbl, 'help': h} for k, lbl, h in lov.PRODUCES],
        'option_specs': json.dumps({p: [{'key': k, 'type': t, 'default': d, 'help': h} for k, t, d, h in lov.OPTIONS[p]]
                                    for p in lov.OPTIONS}),
        'generated_kinds': json.dumps({k: {'label': lbl, 'options': [{'key': key, 'type': t, 'default': d, 'help': h}
                                                                    for key, t, d, h in opts]}
                                       for k, (lbl, opts) in lov.GENERATED_KINDS.items()}),
        'timezones': json.dumps(lov.timezone_choices()),
        'local_zone': str(lov.local_zone()),
    })


def _save_lov(request, data):
    name = str(data.get('name') or '').strip()
    if not lov.NAME_RE.match(name) or name.startswith('$'):
        return {'ok': False, 'error': 'Category name: letters, digits, dot, dash or underscore only (no spaces).'}
    aliases = lov.alias_list(str(data.get('aliases') or ''))
    bad = [a for a in aliases if not lov.NAME_RE.match(a) or a.startswith('$')]
    if bad:
        return {'ok': False, 'error': 'Aliases: letters, digits, dot, dash or underscore only: ' + ', '.join(bad)}
    produces = str(data.get('produces') or 'defined')
    l = ApiLov.objects.filter(pk=data.get('id') or 0).first() or ApiLov(created_by=request.user)
    values = lov.clean_values(data.get('values')) if 'values' in data else list(l.values or [])
    error = lov.validate(produces, data.get('options'), values)
    if error:
        return {'ok': False, 'error': error}
    taken = _lov_names_taken([name] + aliases, l.pk)
    if taken:
        return {'ok': False, 'duplicate': True, 'error': f'"{name}" or one of its aliases is already used by ' + ', '.join(taken) + '.'}
    if l.pk and (l.produces != produces or l.name != name):
        l.state = {}
    l.name, l.aliases, l.description = name, ', '.join(aliases), str(data.get('description') or '')[:2000]
    l.produces, l.options, l.values = produces, lov.clean_options(produces, data.get('options')), values
    l.save()
    return {'ok': True, 'lov': _lov_brief(l)}


def _import_rows(request, text):
    """CSV with the columns category, value (and optional produces, aliases, description)."""
    reader = csv.DictReader(io.StringIO(text))
    fields = [f.strip().lower() for f in (reader.fieldnames or [])]
    if 'category' not in fields:
        return {'ok': False, 'error': 'The file needs a "category" column (download the template).'}
    reader.fieldnames = fields
    created, added, errors = 0, 0, []
    for i, row in enumerate(reader, start=2):
        name = (row.get('category') or '').strip()
        if not name:
            continue
        l = ApiLov.objects.filter(name=name).first()
        if l is None:
            produces = (row.get('produces') or 'defined').strip().lower()
            if produces not in dict(ApiLov.PRODUCES):
                produces = 'defined'
            if not lov.NAME_RE.match(name):
                errors.append(f'line {i}: bad category name "{name}"')
                continue
            if _lov_names_taken([name]):
                errors.append(f'line {i}: "{name}" clashes with a variable or alias')
                continue
            l = ApiLov.objects.create(name=name, produces=produces, aliases=', '.join(lov.alias_list(row.get('aliases') or '')),
                                      description=(row.get('description') or '')[:2000],
                                      options=lov.clean_options(produces, {}), created_by=request.user)
            created += 1
        value = (row.get('value') or '').strip()[:500]
        if value and value not in l.values:
            l.values = list(l.values) + [value]
            l.save(update_fields=['values'])
            added += 1
    return {'ok': True, 'created': created, 'added': added, 'errors': errors[:20]}


@login_required
def api_ws_lov(request):
    """GET: every category, the date formats and the used-values count.
    POST {action, ...}: save | delete | toggle | preview | add_value | remove_value | used | reset_used |
    clear_used | format_add | format_delete | import."""
    if request.method != 'POST':
        counts = dict(ApiLovUsedValue.objects.values_list('lov_id').annotate(n=Count('id')).values_list('lov_id', 'n'))
        return JsonResponse({
            'lovs': [_lov_brief(l, counts.get(l.pk, 0)) for l in ApiLov.objects.all()],
            'formats': _date_formats(),
            'used_total': sum(counts.values()),
        })
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Bad request data.'}, status=400)
    action = data.get('action')
    if action == 'preview':
        produces = str(data.get('produces') or 'defined')
        values = lov.clean_values(data.get('values'))
        error = lov.validate(produces, data.get('options'), values)
        o = lov.clean_options(produces, data.get('options'))
        return JsonResponse({'ok': not error, 'error': error, 'summary': lov.summary(produces, o) if not error else '',
                             'examples': [] if error else lov.example(produces, data.get('options'), values, 3)})
    if action == 'save':
        return JsonResponse(_save_lov(request, data))
    if action == 'import':
        return JsonResponse(_import_rows(request, str(data.get('text') or '')))
    if action == 'format_add':
        name, pattern = str(data.get('name') or '').strip()[:100], str(data.get('pattern') or '').strip()[:100]
        if not name or not pattern:
            return JsonResponse({'ok': False, 'error': 'Give the format a name and a pattern.'})
        if name in dict(lov.BUILTIN_DATE_FORMATS) or ApiLovDateFormat.objects.filter(name=name).exists():
            return JsonResponse({'ok': False, 'error': 'A format with this name already exists.'})
        ApiLovDateFormat.objects.create(name=name, pattern=pattern, created_by=request.user)
        return JsonResponse({'ok': True, 'formats': _date_formats()})
    if action == 'format_delete':
        ApiLovDateFormat.objects.filter(pk=data.get('id') or 0).delete()
        return JsonResponse({'ok': True, 'formats': _date_formats()})
    if action == 'used':
        rows = (ApiLovUsedValue.objects.values('lov_id', 'lov__name', 'project_id', 'project__name')
                .annotate(n=Count('id')).order_by('lov__name', 'project__name'))
        return JsonResponse({'ok': True, 'rows': [{'lov': r['lov_id'], 'name': r['lov__name'], 'project': r['project_id'],
                                                   'project_name': r['project__name'] or 'no project', 'used': r['n']} for r in rows],
                             'total': ApiLovUsedValue.objects.count()})
    if action == 'reset_used':
        qs = ApiLovUsedValue.objects.filter(lov_id=data.get('lov') or 0)
        qs = qs.filter(project_id=data['project']) if data.get('project') else qs.filter(project=None)
        deleted = qs.delete()[0]
        return JsonResponse({'ok': True, 'deleted': deleted})
    if action == 'clear_used':
        deleted = ApiLovUsedValue.objects.all().delete()[0]
        return JsonResponse({'ok': True, 'deleted': deleted})
    l = ApiLov.objects.filter(pk=data.get('id') or 0).first()
    if l is None:
        return JsonResponse({'ok': False, 'error': 'Category not found.'}, status=404)
    if action == 'delete':
        l.delete()
        return JsonResponse({'ok': True})
    if action == 'toggle':
        l.enabled = not l.enabled
        l.save(update_fields=['enabled'])
    elif action == 'add_value':
        value = str(data.get('value') or '').strip()[:500]
        if not value:
            return JsonResponse({'ok': False, 'error': 'Type a value.'})
        if value in l.values:
            return JsonResponse({'ok': False, 'error': f'"{value}" is already in this category.'})
        l.values = list(l.values) + [value]
        l.save(update_fields=['values'])
    elif action == 'remove_value':
        l.values = [v for v in l.values if v != data.get('value')]
        l.save(update_fields=['values'])
    else:
        return JsonResponse({'ok': False, 'error': 'Unknown action.'}, status=400)
    return JsonResponse({'ok': True, 'lov': _lov_brief(l)})


@login_required
def api_lov_template(request):
    """CSV template for the import: one row per value."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['category', 'value', 'produces', 'aliases', 'description'])
    w.writerow(['City', 'Karachi', 'defined', 'city, city_name', 'Cities used in addresses'])
    w.writerow(['City', 'Lahore', '', '', ''])
    w.writerow(['AirlinePrefix', 'PIA', 'unique', 'airline_prefix', 'A unique fragment is added to a base value'])
    resp = HttpResponse(out.getvalue(), content_type='text/csv')
    resp['Content-Disposition'] = 'attachment; filename="lov-template.csv"'
    return resp


# ---------- Dependency Intelligence ----------

@login_required
def collection_intel(request, collection_id):
    """Static dependency analysis of a collection: variable producers and consumers, token chains,
    run-order problems and change impact. Reads only the saved requests - it changes nothing."""
    from . import intel
    collection = get_object_or_404(ApiCollection, pk=collection_id)
    lov_names = set()
    for l in ApiLov.objects.filter(enabled=True):
        lov_names.add(l.name)
        lov_names.update(a.strip() for a in (l.aliases or '').split(',') if a.strip())
    result = intel.analyse(collection, lov_names=lov_names)
    return render(request, 'apitesting/intel.html', {
        'collection': collection, 'result': result, 'result_json': json.dumps(result),
    })


# ---------- Autonomous (rule-based) test generation ----------

def _request_from_scenario(collection, case, scenario, position, folder):
    """Save one generated scenario as a request in the collection (a copy of the API, with the scenario's
    changes). The synced API is never touched."""
    spec = case_spec(case)
    item = CollectionRequest(collection=collection, project=case.project, environment=case.environment,
                             source=case, name=scenario['name'][:600], position=position, folder=folder)
    for f in SPEC_FIELDS:
        setattr(item, f, scenario.get(f, spec.get(f)))
    item.save()
    return item


def _item_from_scenario(collection, source_item, scenario, position, folder):
    """Save one generated scenario as a request, copying the source request's details with the scenario's changes."""
    base = item_spec(source_item)
    item = CollectionRequest(collection=collection, project=source_item.project, environment=source_item.environment,
                             source=source_item.source, name=scenario['name'][:600], position=position, folder=folder)
    for f in SPEC_FIELDS:
        setattr(item, f, scenario.get(f, base.get(f)))
    item.save()
    return item


def _generated_folder_ids(collection):
    """Folder ids that already hold generated tests (the collection-level "Generated tests" folder and any
    API-level "... · tests" folder), with their subfolders, so generation never tests its own output."""
    folders = list(collection.folders.all())
    roots = [f for f in folders
             if (f.parent_id is None and f.name == 'Generated tests') or f.name.endswith('· tests')]
    out, stack = set(), list(roots)
    while stack:
        f = stack.pop()
        out.add(f.pk)
        stack.extend([c for c in folders if c.parent_id == f.pk])
    return out


def generate_tests_for_item(item):
    """Create a folder next to the request (same collection / parent folder) holding its generated test cases."""
    from . import testgen
    collection = item.collection
    scenarios = testgen.generate(item_spec(item))
    parent = item.folder
    folder = CollectionFolder.objects.create(
        collection=collection, parent=parent, name=f'{item.name[:188]} · tests',
        position=(collection.folders.filter(parent=parent).aggregate(m=Max('position'))['m'] or 0) + 1)
    with transaction.atomic():
        for pos, sc in enumerate(scenarios, 1):
            _item_from_scenario(collection, item, sc, pos, folder)
    return folder, len(scenarios)


def generate_tests_for_collection(collection):
    """Create a 'Generated tests' folder with a subfolder per request, each holding that request's cases."""
    from . import testgen
    skip = _generated_folder_ids(collection)
    items = [r for r in collection.ordered_requests() if r.folder_id not in skip]
    if not items:
        return None, 0
    top = CollectionFolder.objects.create(
        collection=collection, parent=None, name='Generated tests',
        position=(collection.folders.filter(parent=None).aggregate(m=Max('position'))['m'] or 0) + 1)
    total = 0
    with transaction.atomic():
        for item in items:
            scenarios = testgen.generate(item_spec(item))
            if not scenarios:
                continue
            sub = CollectionFolder.objects.create(
                collection=collection, parent=top, name=item.name[:200],
                position=(collection.folders.filter(parent=top).aggregate(m=Max('position'))['m'] or 0) + 1)
            for pos, sc in enumerate(scenarios, 1):
                _item_from_scenario(collection, item, sc, pos, sub)
                total += 1
    return top, total


def _int_in(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


@login_required
def api_testgen(request):
    """Generate a suite of positive / negative / boundary / auth tests from a synced API and save them
    as requests in a collection. New page; nothing existing is changed."""
    from . import testgen
    cases = list(ApiTestCase.objects.select_related('project', 'environment', 'folder')
                 .order_by('project__name', 'environment__name', 'folder__name', 'name'))
    collections = list(ApiCollection.objects.all())

    sel_case_id = request.POST.get('case') or request.GET.get('case')
    case = next((c for c in cases if str(c.pk) == str(sel_case_id)), None)
    groups = request.POST.getlist('groups')
    if not groups:
        groups = request.GET.getlist('groups') or testgen.GROUP_KEYS
    neg_status = _int_in(request.POST.get('neg_status'), testgen.DEFAULT_NEG_STATUS, 100, 599)
    auth_status = _int_in(request.POST.get('auth_status'), testgen.DEFAULT_AUTH_STATUS, 100, 599)

    scenarios = []
    if case:
        spec = case_spec(case)
        if 'contract' in groups:      # the last successful response of this API becomes the contract
            import json as _json
            for rr in case.run_history.filter(ok=True, status_code__gte=200, status_code__lt=300)[:5]:
                try:
                    sample = _json.loads((rr.response or {}).get('body') or '')
                except ValueError:
                    continue
                if isinstance(sample, (dict, list)):
                    spec['sample_response'] = sample
                    break
        scenarios = testgen.generate(spec, groups=groups, neg_status=neg_status, auth_status=auth_status)

    if request.method == 'POST' and request.POST.get('action') == 'generate':
        if not case:
            messages.error(request, 'Pick an API to generate tests from.')
        elif not scenarios:
            messages.error(request, 'No scenarios were generated. Tick at least one scenario type.')
        else:
            new_name = request.POST.get('new_collection', '').strip()
            if new_name:
                collection = ApiCollection.objects.create(name=new_name[:200], created_by=request.user)
            else:
                collection = next((c for c in collections if str(c.pk) == request.POST.get('collection')), None)
                if collection is None:
                    messages.error(request, 'Pick a collection to add the tests to, or type a new name.')
                    return redirect(f"{reverse('api_testgen')}?case={case.pk}")
            folder = None
            if request.POST.get('in_folder') == 'on':
                folder = CollectionFolder.objects.create(
                    collection=collection, name=case.name[:200],
                    position=(collection.folders.filter(parent=None).aggregate(m=Max('position'))['m'] or 0) + 1)
            with transaction.atomic():
                position = _next_position(collection, folder)
                for i, scenario in enumerate(scenarios):
                    _request_from_scenario(collection, case, scenario, position + i, folder)
            messages.success(request, f'Generated {len(scenarios)} test request(s) into "{collection.name}".')
            return redirect('api_collection_run', collection_id=collection.pk)

    # group the API picker by project · environment
    picker = {}
    for c in cases:
        key = f'{c.project.name} · {c.environment.name if c.environment else "no environment"}'
        picker.setdefault(key, []).append(c)
    return render(request, 'apitesting/testgen.html', {
        'cases': cases, 'picker': [{'label': k, 'cases': v} for k, v in picker.items()],
        'collections': collections, 'case': case, 'scenarios': scenarios,
        'summary': testgen.summary(scenarios), 'groups': testgen.GROUPS, 'chosen': set(groups),
        'neg_status': neg_status, 'auth_status': auth_status,
    })
