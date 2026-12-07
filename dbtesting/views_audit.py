from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import render

from .models import AuditLog
from .views import _pick_project

PAGE_SIZE = 50


@login_required
def audit_home(request):
    """Every statement sent (or refused) to a database of the project: who, where, what kind, what happened."""
    project, projects = _pick_project(request)
    rows, page = [], None
    outcome, source, who = (request.GET.get(k, '').strip() for k in ('outcome', 'source', 'user'))
    if project is not None:
        qs = AuditLog.objects.filter(project=project)
        if outcome in ('ok', 'blocked', 'error'):
            qs = qs.filter(outcome=outcome)
        if source:
            qs = qs.filter(source=source)
        if who:
            qs = qs.filter(username__icontains=who)
        page = Paginator(qs, PAGE_SIZE).get_page(request.GET.get('page'))
        rows = list(page)
    return render(request, 'dbtesting/audit.html', {
        'project': project, 'projects': projects, 'rows': rows, 'page': page, 'outcome': outcome, 'source': source,
        'who': who, 'sources': ['studio', 'dq', 'export', 'explain']})
