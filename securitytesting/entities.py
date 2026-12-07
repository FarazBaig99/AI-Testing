"""The planning screens (requirements, targets, scan profiles, test plans, policies) share one list/form/save code.
Each entity is described once here: its model, its form fields and the columns of its table."""
from datetime import date

from . import rules
from .models import SecPolicy, SecRequirement, SecScanProfile, SecTarget, SecTestPlan

PRIORITIES = ['Critical', 'High', 'Medium', 'Low']
CATEGORIES = ['Authentication', 'Authorization', 'Session management', 'Data protection', 'Input validation', 'Configuration',
              'Logging & monitoring', 'Cryptography', 'API security', 'Other']


def pair(choice):
    """A choice is 'Text' or ('value', 'Text')."""
    return choice if isinstance(choice, (tuple, list)) else (choice, choice)


def F(name, label, kind='text', choices=None, required=False, wide=False):
    return {'name': name, 'label': label, 'kind': kind, 'choices': choices or [], 'required': required, 'wide': wide}


ENTITIES = {
    'requirements': {
        'model': SecRequirement, 'label': 'Security Requirements', 'one': 'requirement', 'icon': 'list-check',
        'about': 'What the application must do to be secure, with acceptance criteria you can test.',
        'fields': [F('title', 'Title', required=True, wide=True), F('description', 'Description', 'textarea', wide=True),
                   F('category', 'Security category', 'select', CATEGORIES), F('priority', 'Priority', 'select', PRIORITIES, True),
                   F('acceptance', 'Acceptance criteria', 'textarea', wide=True), F('module', 'Module'),
                   F('source', 'Source document'), F('owner', 'Owner'),
                   F('status', 'Status', 'select', ['Draft', 'Active', 'Retired'], True),
                   F('approval', 'Approval', 'select', ['Pending', 'Approved', 'Rejected'], True)],
        'columns': ['code', 'title', 'category', 'priority', 'owner', 'status', 'approval'],
    },
    'targets': {
        'model': SecTarget, 'label': 'Scope & Targets', 'one': 'target', 'icon': 'bullseye',
        'about': 'Only authorized targets may ever be tested. Production targets stay off until someone with authority approves them.',
        'fields': [F('kind', 'Type', 'select', SecTarget.KINDS, True), F('name', 'Name', required=True),
                   F('location', 'URL / host / path', required=True, wide=True),
                   F('environment', 'Environment', 'select', rules.ENVIRONMENTS, True), F('owner', 'Owner (who can allow testing)'),
                   F('window', 'Allowed testing window'), F('limits', 'Scan limits'),
                   F('excluded', 'Excluded paths', 'textarea', wide=True),
                   F('authorization', 'Authorization record (who allowed it, ticket or e-mail reference)', 'textarea', wide=True)],
        'columns': ['name', 'kind_name', 'location', 'environment', 'authorization_state'],
    },
    'profiles': {
        'model': SecScanProfile, 'label': 'Scan Profiles', 'one': 'scan profile', 'icon': 'sliders',
        'about': 'Saved settings for a kind of scan: how hard it may push, what it must skip.',
        'fields': [F('name', 'Profile name', required=True), F('kind', 'Type', 'select', SecScanProfile.TYPES, True),
                   F('rate_limit', 'Rate limit (requests per second)'), F('timeout', 'Timeout (seconds)'),
                   F('intensity', 'Scan intensity', 'select', ['Low', 'Medium', 'High'], True), F('auth', 'Authentication used'),
                   F('excluded', 'Excluded endpoints', 'textarea', wide=True)],
        'columns': ['name', 'kind', 'intensity', 'rate_limit', 'timeout', 'version'],
    },
    'plans': {
        'model': SecTestPlan, 'label': 'Test Plans', 'one': 'test plan', 'icon': 'clipboard-check',
        'about': 'The scope, environment, dates and approach of one round of security testing.',
        'fields': [F('name', 'Test plan name', required=True, wide=True), F('environment', 'Environment', 'select', rules.ENVIRONMENTS, True),
                   F('testing_type', 'Testing type', 'select', SecScanProfile.TYPES), F('scope', 'Scope', 'textarea', wide=True),
                   F('targets', 'Targets', 'refs', 'targets', wide=True), F('requirements', 'Security requirements', 'refs', 'requirements', wide=True),
                   F('approach', 'Testing approach', 'textarea', wide=True), F('start_date', 'Start date', 'date'),
                   F('end_date', 'End date', 'date'), F('tester', 'Assigned security tester'),
                   F('approval', 'Approval status', 'select', ['Pending', 'Approved', 'Rejected'], True)],
        'columns': ['code', 'name', 'environment', 'testing_type', 'start_date', 'tester', 'approval'],
    },
    'policies': {
        'model': SecPolicy, 'label': 'Policies & Standards', 'one': 'policy', 'icon': 'journal-text',
        'about': 'The rules the application is held against. Findings and requirements are judged against these.',
        'fields': [F('kind', 'Policy', 'select', SecPolicy.KINDS, True), F('title', 'Title', required=True),
                   F('body', 'Policy text', 'textarea', wide=True)],
        'columns': ['kind', 'title', 'version', 'updated_at'],
    },
}
NAV = [('requirements', 'Requirements'), ('plans', 'Test Plans'), ('targets', 'Scope & Targets'), ('profiles', 'Scan Profiles'), ('policies', 'Policies')]


def clean(entity, post, project):
    """(values, refs, error). refs = {field: [objects]} for the many-to-many fields. Nothing is guessed."""
    values, refs = {}, {}
    for f in entity['fields']:
        raw = post.get(f['name'], '').strip() if f['kind'] != 'refs' else None
        if f['kind'] == 'refs':
            model = ENTITIES[f['choices']]['model']
            ids = [i for i in post.getlist(f['name']) if str(i).isdigit()]
            objs = list(model.objects.filter(project=project, pk__in=ids))
            if len(objs) != len(set(ids)):
                return None, None, f'One of the chosen {f["label"].lower()} does not belong to this project.'
            refs[f['name']] = objs
            continue
        if f['required'] and not raw:
            return None, None, f'{f["label"]} is required.'
        if f['kind'] == 'select':
            if raw and raw not in {pair(c)[0] for c in f['choices']}:
                return None, None, f'{f["label"]}: choose one of the listed values.'
        elif f['kind'] == 'date':
            if raw:
                try:
                    raw = date.fromisoformat(raw)
                except ValueError:
                    return None, None, f'{f["label"]} must be a date.'
            else:
                raw = None
        values[f['name']] = raw
    if values.get('start_date') and values.get('end_date') and values['end_date'] < values['start_date']:
        return None, None, 'The end date is before the start date.'
    return values, refs, ''


def cell(obj, column):
    value = getattr(obj, column, '')
    if callable(value):
        value = value()
    return '' if value is None else value
