"""Turns a fetched API / collection / workflow into the plain requests k6 will send.

L2 module: it reuses API Testing's own request builder (spec -> method, url, headers, body), so load sends exactly what
API Testing sends. It refuses what it cannot send honestly: a request that still has an unresolved {{variable}}
(for example a token captured by an earlier step), a workflow that hands values from one step to the next, or an
authentication type that needs a login first. A refusal says what and where; nothing is guessed."""
from urllib.parse import unquote

from django.db.models import Q

from apitesting import runner as api_runner
from apitesting import scripting
from apitesting.models import ApiCollection, ApiTestCase, ApiWorkflow, CollectionRequest
from apitesting.workflows import _order
from apitesting.workspace import case_spec, item_spec

MAX_CALLS = 50
EXECUTABLE = ('case', 'request', 'collection', 'workflow')
SIMPLE_AUTH = ('none', 'bearer', 'basic', 'apikey')


def _expected(spec):
    """The status the call must answer with, or None = any 2xx."""
    value = spec.get('expected_status')
    return int(value) if value else None


def _leftover(text):
    match = scripting.VAR_RE.search(text or '')
    return match.group(0) if match else ''


def _one(name, spec, env, collection):
    """(call, problems, notes) for one request spec."""
    scopes = scripting.load_scopes(env, collection)
    spec = {k: scopes.substitute(v) for k, v in dict(spec).items()}
    problems, notes = [], []
    auth_type = (spec.get('auth') or {}).get('type', 'none') or 'none'
    if auth_type not in SIMPLE_AUTH:
        problems.append(f'"{name}": authentication "{auth_type}" needs a login first, which a load test does not do.')
    if (spec.get('pre_request_script') or '').strip():
        notes.append(f'"{name}" has a pre-request script. Scripts are not run under load, so the request is sent as saved.')
    try:
        method, url, headers, data = api_runner.build(spec, env)
    except api_runner.RequestError as exc:
        return None, problems + [f'"{name}": {exc}'], notes
    body = None
    if data is not None:
        try:
            body = data.decode('utf-8')
        except UnicodeDecodeError:
            problems.append(f'"{name}": a binary body cannot be sent in a load test.')
    for where, text in (('URL', unquote(url)), ('a header', ' '.join(f'{k}: {v}' for k, v in headers.items())), ('the body', body or '')):
        left = _leftover(text)
        if left:
            problems.append(f'"{name}": {where} still has {left}. Give it a value in the environment, or remove it.')
    if problems:
        return None, problems, notes
    return {'name': name[:150], 'method': method, 'url': url, 'headers': headers, 'body': body, 'expected': _expected(spec)}, [], notes


def _scope(project):
    return Q(project=project) | Q(environment__project=project)


def plan_calls(project, kind, ref_id):
    """(calls, problems, notes) for one subject of the project. Calls are in the order they run."""
    items = []                                              # (name, spec, env, collection)
    problems, notes = [], []
    if kind == 'case':
        case = ApiTestCase.objects.filter(project=project, pk=ref_id).select_related('environment', 'project').first()
        if case:
            items.append((case.name, case_spec(case), case.environment, None))
    elif kind == 'request':
        item = CollectionRequest.objects.filter(_scope(project), pk=ref_id).select_related('collection', 'environment', 'project').first()
        if item:
            items.append((item.name, item_spec(item), item.environment, item.collection))
    elif kind == 'collection':
        col = ApiCollection.objects.filter(pk=ref_id).first()
        if col:
            for item in col.ordered_requests():
                if item.project_id == project.pk or (item.environment_id and item.environment.project_id == project.pk):
                    items.append((item.name, item_spec(item), item.environment, col))
    elif kind == 'workflow':
        wf = ApiWorkflow.objects.filter(pk=ref_id).select_related('environment', 'collection').first()
        if wf:
            nodes, edges = list(wf.nodes.all()), list(wf.edges.all())
            if any(e.mappings for e in edges):
                problems.append(f'Workflow "{wf.name}" hands values from one step to the next. A load test cannot do that yet, '
                                'so it would send wrong requests. Pick the single APIs instead.')
            by_id = {n.pk: n for n in nodes}
            order, _ = _order(nodes, edges)
            for nid in order:
                node = by_id[nid]
                items.append((node.name or f'Step {len(items) + 1}', dict(node.spec or {}), node.environment or wf.environment, wf.collection))
    else:
        return [], [f'"{kind}" cannot be run as an API load test.'], []
    if not items:
        return [], ['Nothing to send: this item has no requests (or it was deleted).'], []
    if len(items) > MAX_CALLS:
        return [], [f'It has {len(items)} requests. A load test can use at most {MAX_CALLS}.'], []
    calls = []
    for name, spec, env, collection in items:
        call, bad, note = _one(name, spec, env, collection)
        problems += bad
        notes += note
        if call:
            calls.append(call)
    if problems:
        return [], problems, notes
    return calls, [], notes


def planned_seconds(load, call_count):
    """How long a run is expected to take (an estimate when only a loop count is given)."""
    delay = load.get('start_delay_s', 0)
    if load.get('duration_s'):
        return delay + load['duration_s']
    think = load.get('think_time_s', 0)
    per_loop = call_count * (think + 1)
    return max(10, delay + load.get('ramp_up_s', 0) + load.get('loop_count', 1) * per_loop)
