"""What a performance scenario can be built from: the API test cases, saved requests, workflows and database steps that
already exist in the project. Nothing is copied: a scenario only points at them, so it follows what the testers maintain."""
from django.db.models import Q

from apitesting.models import ApiCollection, ApiTestCase, ApiWorkflow, CollectionRequest
from dbtesting.models import DbStep

KINDS = [('collection', 'Collection'), ('case', 'API test case'), ('request', 'Saved request'), ('workflow', 'Workflow'), ('db', 'Database query')]
KIND_NAMES = dict(KINDS)
WRITE_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}


def _method_risk(method):
    return 'Sends %s: changes data on every virtual user iteration.' % method if (method or '').upper() in WRITE_METHODS else ''


def _node_method(node):
    spec = node.spec or {}
    if spec.get('method'):
        return spec['method']
    if node.source_id:
        return node.source.method
    if node.case_id:
        return node.case.method
    return ''


def catalog(project):
    """{kind: [{id, label, detail, risk}]} of everything in the project that a scenario can use."""
    cases = ApiTestCase.objects.filter(project=project).select_related('folder')
    requests_ = CollectionRequest.objects.filter(Q(project=project) | Q(environment__project=project)).select_related('collection')
    workflows = (ApiWorkflow.objects.filter(Q(environment__project=project) | Q(nodes__case__project=project) | Q(nodes__source__project=project))
                 .distinct().prefetch_related('nodes__source', 'nodes__case'))
    steps = DbStep.objects.filter(project=project).select_related('connection')
    collections = ApiCollection.objects.filter(requests__in=requests_).distinct()
    out = {
        'collection': [{'id': c.pk, 'label': c.name, 'detail': f'{c.requests.filter(Q(project=project) | Q(environment__project=project)).count()} request(s)',
                        'risk': 'Has requests that change data (POST/PUT/PATCH/DELETE).' if c.requests.filter(method__in=WRITE_METHODS).filter(Q(project=project) | Q(environment__project=project)).exists() else ''}
                       for c in collections],
        'case': [{'id': c.pk, 'label': c.name, 'detail': f'{c.method} {c.path}', 'risk': _method_risk(c.method)} for c in cases],
        'request': [{'id': r.pk, 'label': r.name, 'detail': f'{r.method} {r.url} · {r.collection.name}', 'risk': _method_risk(r.method)}
                    for r in requests_],
        'workflow': [],
        'db': [],
    }
    for w in workflows:
        nodes = list(w.nodes.all())
        writes = sorted({m.upper() for m in (_node_method(n) for n in nodes) if m and m.upper() in WRITE_METHODS})
        out['workflow'].append({'id': w.pk, 'label': w.name, 'detail': f'{len(nodes)} API call(s)',
                                'risk': ('Contains %s calls: changes data on every iteration.' % '/'.join(writes)) if writes else ''})
    for s in steps:
        sql = (s.sql or '').strip()
        out['db'].append({'id': s.pk, 'label': s.name, 'detail': (s.connection.name if s.connection_id else 'All databases') + ' · ' + (sql[:70] or 'no SQL yet'),
                          'risk': '' if sql else 'This step has no SQL yet.'})
    return out


def _calls(requests_):
    return [{'name': r.name, 'method': r.method, 'url': r.url} for r in requests_][:300]


def fetch(project, kind, ref_id):
    """(name, data) of one source in this project, or None. data is what the performance team needs to see."""
    try:
        ref_id = int(ref_id)
    except (TypeError, ValueError):
        return None
    scope = Q(project=project) | Q(environment__project=project)
    if kind == 'case':
        c = ApiTestCase.objects.filter(project=project, pk=ref_id).select_related('folder', 'environment').first()
        if c:
            return c.name, {'method': c.method, 'path': c.path, 'url': c.url, 'expected_status': c.expected_status,
                            'folder': c.folder.name, 'environment': c.environment.name if c.environment_id else '',
                            'has_body': bool(c.body), 'writes': c.method.upper() in WRITE_METHODS}
    elif kind == 'request':
        r = CollectionRequest.objects.filter(scope, pk=ref_id).select_related('collection').first()
        if r:
            return r.name, {'method': r.method, 'url': r.url, 'collection': r.collection.name, 'expected_status': r.expected_status,
                            'has_body': bool(r.body), 'writes': r.method.upper() in WRITE_METHODS}
    elif kind == 'collection':
        col = ApiCollection.objects.filter(pk=ref_id, requests__in=CollectionRequest.objects.filter(scope)).distinct().first()
        if col:
            reqs = list(col.requests.filter(scope))
            return col.name, {'calls': _calls(reqs), 'count': len(reqs), 'writes': any(r.method.upper() in WRITE_METHODS for r in reqs)}
    elif kind == 'workflow':
        w = next((x for x in catalog_workflows(project) if x.pk == ref_id), None)
        if w:
            nodes = list(w.nodes.all())
            calls = [{'name': n.name or f'node {n.pk}', 'method': _node_method(n), 'url': (n.spec or {}).get('url') or
                      (n.source.url if n.source_id else n.case.url if n.case_id else '')} for n in nodes]
            return w.name, {'calls': calls, 'count': len(calls), 'writes': any((c['method'] or '').upper() in WRITE_METHODS for c in calls)}
    elif kind == 'db':
        s = DbStep.objects.filter(project=project, pk=ref_id).select_related('connection').first()
        if s:
            return s.name, {'sql': (s.sql or '')[:4000], 'connection': s.connection.name if s.connection_id else 'All databases',
                            'checks': len(s.checks or [])}
    return None


def catalog_workflows(project):
    return list(ApiWorkflow.objects.filter(Q(environment__project=project) | Q(nodes__case__project=project) | Q(nodes__source__project=project))
                .distinct().prefetch_related('nodes__source', 'nodes__case'))


def clean_items(post, project):
    """(items, error): [{kind, id, percent}] from the form; every item must exist in the project, shares add up to 100."""
    kinds, ids, percents = post.getlist('item_kind'), post.getlist('item_id'), post.getlist('item_percent')
    cat = {k: {row['id']: row for row in rows} for k, rows in catalog(project).items()}
    items, seen, total = [], set(), 0.0
    for i, kind in enumerate(kinds):
        raw_id = ids[i] if i < len(ids) else ''
        raw_pct = percents[i] if i < len(percents) else ''
        if not kind and not raw_id and not raw_pct.strip():
            continue
        if kind not in KIND_NAMES or not str(raw_id).isdigit() or int(raw_id) not in cat[kind]:
            return None, 'One of the chosen items does not exist in this project any more.'
        key = (kind, int(raw_id))
        if key in seen:
            return None, f'"{cat[kind][int(raw_id)]["label"]}" is added twice.'
        try:
            pct = float(raw_pct)
        except ValueError:
            return None, f'Share of "{cat[kind][int(raw_id)]["label"]}" must be a number.'
        if not 0.1 <= pct <= 100:
            return None, f'Share of "{cat[kind][int(raw_id)]["label"]}" must be between 0.1 and 100.'
        seen.add(key)
        total += pct
        items.append({'kind': kind, 'id': int(raw_id), 'percent': pct})
    if not items:
        return None, 'Add at least one API, workflow or database query.'
    if abs(total - 100) > 0.01:
        return None, f'The shares add up to {round(total, 2)}%. They must add up to exactly 100%.'
    return items, ''


def resolve(project, items):
    """The saved items with their current names and risks; an item whose source was deleted says so."""
    cat = {k: {row['id']: row for row in rows} for k, rows in catalog(project).items()}
    out = []
    for it in items:
        row = cat.get(it['kind'], {}).get(it['id'])
        out.append({**it, 'kind_name': KIND_NAMES.get(it['kind'], it['kind']), 'missing': row is None,
                    'label': row['label'] if row else 'No longer exists', 'detail': row['detail'] if row else '',
                    'risk': row['risk'] if row else 'The source was deleted. Remove this item.'})
    return out
