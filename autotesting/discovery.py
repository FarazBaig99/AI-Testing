"""Project Discovery: the Mentor looks at what already exists in BaigNova for this project, by itself,
instead of asking the user to re-type everything.

Honest about gaps: Requirements & Docs and Business Scenarios are not built yet in BaigNova (still
"coming soon" placeholders as of this module's build), so nothing can be pulled from there. Test
Management (modules, test cases, and each test case's RTM requirement/details) IS real, queryable data.
"""

NOT_AVAILABLE = [
    'Requirements & Docs (not built yet in BaigNova — no documents stored there)',
    'Business Scenarios (not built yet in BaigNova — no scenarios stored there)',
]


def summarize(project):
    modules = list(project.modules.all())
    cases = list(project.test_cases.select_related('module').all())
    rtm_items = [(c.rtm_requirement, c.rtm_details) for c in cases if c.rtm_requirement]
    return {
        'project_name': project.name,
        'project_type': project.project_type,
        'project_description': project.description,
        'modules': [m.name for m in modules],
        'test_cases_count': len(cases),
        'sample_test_cases': [c.title for c in cases[:12]],
        'rtm_items': rtm_items[:12],
        'not_available': NOT_AVAILABLE,
    }


def render_text(summary):
    lines = [
        f"Project: {summary['project_name']} ({summary['project_type']})",
        summary['project_description'] or '(no project description on file)', '',
        f"Modules found: {len(summary['modules'])}",
    ]
    if summary['modules']:
        lines.append('  ' + ', '.join(summary['modules']))
    lines.append(f"Test cases found: {summary['test_cases_count']}")
    if summary['sample_test_cases']:
        lines.append('  e.g. ' + '; '.join(summary['sample_test_cases']))
    lines.append(f"Requirement references (RTM) on test cases: {len(summary['rtm_items'])}")
    for req, details in summary['rtm_items'][:6]:
        lines.append(f'  - {req}' + (f': {details[:120]}' if details else ''))
    lines.append('')
    lines.append('Could NOT find in BaigNova (ask the user):')
    for item in summary['not_available']:
        lines.append(f'  - {item}')
    return '\n'.join(lines)
