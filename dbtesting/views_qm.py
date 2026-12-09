from urllib.parse import urlsplit

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from projects.models import Project

from . import qm_adapters, qm_analysis, qm_session
from .models import DbConnection, QmSession
from .views import _pick_project
from .views_studio import _body


def _stamp(dt):
    return timezone.localtime(dt).strftime('%H:%M:%S') if dt else ''


def session_json(s):
    return {'id': s.pk, 'name': s.name or s.app_url, 'url': s.app_url, 'status': s.status, 'error': s.error,
            'database': s.connection.name if s.connection_id else 'All databases',
            'started': timezone.localtime(s.started_at).strftime('%d %b %H:%M'), 'ended': _stamp(s.ended_at),
            'events': s.events.count()}


def timeline_json(session):
    built = qm_analysis.build(session, list(session.events.all()))
    actions = []
    for a in built['actions']:
        actions.append({'id': a['id'], 'label': a['label'], 'at': _stamp(a['at']), 'page': a.get('page', ''),
                        'summary': a['summary'],
                        'api': [dict(x, at=_stamp(x['at'])) for x in a['api']],
                        'sql': [dict(x, at=_stamp(x['at'])) for x in a['sql']]})
    info = [{'at': _stamp(e.at), 'text': (e.data or {}).get('text', ''), 'fix': (e.data or {}).get('fix', '')} for e in session.events.filter(kind='info')]
    return {'actions': actions, 'findings': built['findings'], 'totals': built['totals'], 'info': info}


@login_required
def qm_home(request):
    project, projects = _pick_project(request)
    return render(request, 'dbtesting/querymanager.html', {'project': project, 'projects': projects})


@login_required
def qm_data(request):
    project, _ = _pick_project(request)
    if project is None:
        return JsonResponse({'ok': False, 'error': 'No project.'}, status=404)
    qm_session.mark_orphans()
    return JsonResponse({
        'ok': True, 'playwright': qm_session.playwright_available(), 'cdp_ready': qm_session.cdp_ready(),
        'connections': [{'id': c.pk, 'name': c.name, 'type': c.type_label, 'supported': c.db_type in qm_adapters.POLLERS,
                         'hint': qm_adapters.hint_for(c.db_type)} for c in project.db_connections.all()],
        'sessions': [session_json(s) for s in project.qm_sessions.select_related('connection')[:30]],
    })


@login_required
@require_POST
def qm_enable_sharing(request):
    """One-time step: relaunches the user's own Chrome with remote debugging turned on, so every session after this
    can share that running Chrome instead of needing it closed each time."""
    try:
        qm_session.launch_chrome_with_debugging()
    except qm_session.QmError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True})


@login_required
@require_POST
def qm_start(request):
    data = _body(request)
    project = get_object_or_404(Project, pk=data.get('project') or 0)
    everything = data.get('connection') in ('all', '', None)
    conn = None if everything else DbConnection.objects.filter(pk=data.get('connection') or 0, project=project).first()
    url = str(data.get('url', '')).strip()
    parts = urlsplit(url)
    if conn is None and not everything:
        return JsonResponse({'ok': False, 'error': 'Pick the database to watch.'}, status=400)
    if everything and not project.db_connections.exists():
        return JsonResponse({'ok': False, 'error': 'This project has no database connection yet.'}, status=400)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return JsonResponse({'ok': False, 'error': 'Enter the application URL, starting with http:// or https://.'}, status=400)
    if conn is not None and conn.db_type not in qm_adapters.POLLERS:
        return JsonResponse({'ok': False, 'error': f'The Query Manager does not support {conn.type_label} yet.'}, status=400)
    try:
        slow = max(1, int(data.get('slow_ms') or 1000))
    except (TypeError, ValueError):
        slow = 1000
    session = QmSession.objects.create(project=project, connection=conn, app_url=url[:500], created_by=request.user,
                                       name=str(data.get('name', ''))[:200], slow_ms=slow, use_profile=bool(data.get('use_profile')))
    try:
        qm_session.start_session(session, headless=bool(data.get('headless')), use_profile=session.use_profile)
    except qm_session.QmError as exc:
        session.status, session.error = 'error', str(exc)[:500]
        session.ended_at = timezone.now()
        session.save(update_fields=['status', 'error', 'ended_at'])
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'session': session_json(session)})


@login_required
def qm_timeline(request, session_id):
    session = get_object_or_404(QmSession.objects.select_related('connection'), pk=session_id)
    return JsonResponse({'ok': True, 'session': session_json(session), 'timeline': timeline_json(session)})


@login_required
@require_POST
def qm_stop(request, session_id):
    session = get_object_or_404(QmSession, pk=session_id)
    stopped = qm_session.stop_session(session.pk)
    if not stopped and session.status in ('starting', 'running'):
        qm_session.mark_orphans()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def qm_delete(request, session_id):
    session = get_object_or_404(QmSession, pk=session_id)
    qm_session.stop_session(session.pk)
    session.delete()
    return JsonResponse({'ok': True})
