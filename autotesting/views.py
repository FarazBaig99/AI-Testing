from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Max
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from projects.models import Project

from dbtesting.qm_session import QmError, cdp_ready, default_chrome_profile

from . import (ai, app_config_schema, architect, codegen, crypto, discovery, execution, ide, mentor_engine,
              recorder, repo_runner, scaffold, scan)
from .models import (AISettings, AppConfig, ArchitectureDecision, AssistantMessage, AutomationWorkspace,
                     ExecutionRun, Lesson, MentorMessage, RecordedSession, RepoElement, RepoPage, RepoRun,
                     RepoTestCase, RepoTestStep, ScanSession)
from .studio_runner.locators import to_code


@login_required
def ai_settings(request):
    settings = AISettings.load()
    if request.method == 'POST':
        if request.POST.get('action') == 'test':
            ok, info = ai.test_connection()
            (messages.success if ok else messages.error)(request, info)
            return redirect('automation_ai_settings')
        settings.model = request.POST.get('model', '').strip()[:100] or 'claude-sonnet-4-5'
        if request.POST.get('api_key'):           # blank keeps the saved key
            settings.api_key = request.POST['api_key'].strip()[:255]
        if request.POST.get('clear_api_key') == 'on':
            settings.api_key = ''
        settings.save()
        messages.success(request, 'AI settings saved.')
        return redirect('automation_ai_settings')
    return render(request, 'autotesting/ai_settings.html', {'settings': settings})


@login_required
def workspace(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws, _ = AutomationWorkspace.objects.get_or_create(project=project)

    if not ws.mode_chosen:
        if request.method == 'POST' and request.POST.get('action') == 'choose_mode':
            mode = request.POST.get('mode')
            if mode in dict(AutomationWorkspace.MODES):
                ws.mode = mode
                ws.mentor_locked = (mode == 'mentor')
                ws.save(update_fields=['mode', 'mentor_locked'])
                return redirect('automation_workspace', pk=pk)
        return render(request, 'autotesting/choose_mode.html', {'project': project, 'workspace': ws})

    if ws.mode == 'mentor' and not ws.mentor_cleared:
        return redirect('automation_mentor', pk=pk)
    if ws.mode == 'direct' and not ws.direct_project_types:
        return redirect('automation_project_type', pk=pk)
    if ws.mode == 'direct' and not ws.environment_id and project.api_environments.exists():
        return redirect('automation_environment', pk=pk)
    if ws.mode == 'direct' and ws.direct_project_types and not ws.app_config_done:
        return redirect('automation_app_config', pk=pk)
    return render(request, 'autotesting/direct.html', {
        'project': project, 'workspace': ws,
        'decisions': ws.decisions.order_by('-created_at'),
    })


@login_required
def automation_project_type(request, pk):
    """Automation by Self: what kind of project is this (one or more) — asked right after the project is
    picked, before environment/stack. Own vocabulary from the Mentor path's APP_TYPES question."""
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    if request.method == 'POST':
        chosen = request.POST.getlist('project_types')
        valid = dict(AutomationWorkspace.PROJECT_TYPES)
        ws.direct_project_types = [c for c in chosen if c in valid]
        if not ws.direct_project_types:
            messages.error(request, 'Choose at least one project type.')
        else:
            ws.save(update_fields=['direct_project_types'])
            return redirect('automation_workspace', pk=pk)
    return render(request, 'autotesting/project_type.html', {'project': project, 'workspace': ws})


@login_required
def automation_app_config(request, pk):
    """Automation by Self: Step 2 — dynamic, per-project-type configuration (PROJECT_TYPES selected
    on the previous step each get their own tab/fields; 'Specialized' additionally picks a sub-type).
    One POST saves every tab at once (fields are prefixed "<type>__<field>")."""
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    types = ws.direct_project_types or []
    existing = {c.project_type: c for c in ws.app_configs.all()}

    if request.method == 'POST':
        for ptype in types:
            if ptype == 'Specialized':
                subtype = request.POST.get(f'{ptype}__subtype', '')
                fields = app_config_schema.specialized_fields(subtype)
            else:
                subtype = ''
                fields = app_config_schema.schema_for(ptype)
            cfg = existing.get(ptype) or AppConfig(workspace=ws, project_type=ptype)
            data = {'_subtype': subtype} if ptype == 'Specialized' else {}
            secret_values = crypto.decrypt_secrets(cfg.secrets)
            for f in fields:
                key = f'{ptype}__{f["name"]}'
                if f['type'] == 'checkbox':
                    data[f['name']] = request.POST.get(key) == 'on'
                elif f['type'] == 'password':
                    new_val = request.POST.get(key, '').strip()
                    if new_val:
                        secret_values[f['name']] = new_val
                else:
                    data[f['name']] = request.POST.get(key, '').strip()
            cfg.data = data
            cfg.secrets = crypto.encrypt_secrets(secret_values)
            cfg.save()
        ws.app_config_done = True
        ws.save(update_fields=['app_config_done'])
        messages.success(request, 'Application configuration saved.')
        return redirect('automation_workspace', pk=pk)

    def build_rows(fields, data, secret_values):
        rows = []
        for f in fields:
            row = dict(f)
            if f['type'] == 'password':
                row['has_value'] = bool(secret_values.get(f['name']))
            else:
                row['value'] = data.get(f['name'], '')
            rows.append(row)
        return rows

    tabs = []
    for ptype in types:
        cfg = existing.get(ptype)
        data = cfg.data if cfg else {}
        secret_values = crypto.decrypt_secrets(cfg.secrets) if cfg else {}
        current_subtype = data.get('_subtype', '')
        if ptype == 'Specialized':
            sub_groups = [{'code': code, 'label': label,
                          'fields': build_rows(app_config_schema.specialized_fields(code),
                                               data if code == current_subtype else {}, secret_values)}
                         for code, label in app_config_schema.SPECIALIZED_SUBTYPES]
            tabs.append({'code': ptype, 'label': dict(AutomationWorkspace.PROJECT_TYPES).get(ptype, ptype),
                        'specialized': True, 'subtype': current_subtype, 'sub_groups': sub_groups})
        else:
            fields = build_rows(app_config_schema.schema_for(ptype), data, secret_values)
            login_required_value = any(f['name'] == 'login_required' and f.get('value') for f in fields)
            tabs.append({'code': ptype, 'label': dict(AutomationWorkspace.PROJECT_TYPES).get(ptype, ptype),
                        'specialized': False, 'fields': fields, 'login_required_value': login_required_value})
    return render(request, 'autotesting/app_config.html', {'project': project, 'workspace': ws, 'tabs': tabs})


@login_required
def automation_environment(request, pk):
    """Automation by Self: pick which of the project's environments automation runs against — asked once,
    right after the project, before anything else (Object Repository/Recorder/Execution all default to it)."""
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    envs = project.api_environments.all()
    if request.method == 'POST':
        env = envs.filter(pk=request.POST.get('environment')).first()
        if not env:
            messages.error(request, 'Choose an environment.')
        else:
            ws.environment = env
            ws.save(update_fields=['environment'])
            return redirect('automation_workspace', pk=pk)
    return render(request, 'autotesting/environment.html', {'project': project, 'workspace': ws, 'environments': envs})


@login_required
def automation_start(request):
    """Sidebar entry point for Automation Testing: choose AI Automation Mentor or Automation by Self, before
    picking a project — the mode decides what happens next, not the other way round."""
    return render(request, 'autotesting/start.html')


@login_required
def automation_pick_project(request):
    mode = request.GET.get('mode', 'mentor')
    if mode not in dict(AutomationWorkspace.MODES):
        mode = 'mentor'
    projects = Project.objects.order_by('name')
    return render(request, 'autotesting/pick_project.html', {'mode': mode, 'mode_label': dict(AutomationWorkspace.MODES)[mode],
                                                              'projects': projects})


@login_required
def automation_enter(request, pk):
    """Commits the mode chosen on the landing page to this project's workspace (first time only — the
    AI Automation Mentor's commitment cannot be casually re-chosen once set), then routes onward."""
    project = get_object_or_404(Project, pk=pk)
    ws, _ = AutomationWorkspace.objects.get_or_create(project=project)
    requested_mode = request.GET.get('mode', 'mentor')
    if requested_mode not in dict(AutomationWorkspace.MODES):
        requested_mode = 'mentor'
    if not ws.mode_chosen:
        ws.mode = requested_mode
        ws.mentor_locked = (requested_mode == 'mentor')
        ws.save(update_fields=['mode', 'mentor_locked'])
    elif ws.mode != requested_mode:
        messages.info(request, f'This project already committed to "{ws.get_mode_display()}" — that choice cannot be changed here.')
    return redirect('automation_workspace', pk=pk)


@login_required
def automation_app_types(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    if request.method == 'POST':
        chosen = request.POST.getlist('app_types')
        valid = dict(AutomationWorkspace.APP_TYPES)
        ws.app_types = [c for c in chosen if c in valid] or ['Web']
        ws.save(update_fields=['app_types'])
        return redirect('automation_discovery', pk=pk)
    guess = {'Web': ['Web'], 'Mobile': ['Mobile'], 'Desktop': ['Desktop'],
             'Hybrid': ['Web', 'Mobile']}.get(project.project_type, [])
    return render(request, 'autotesting/app_types.html', {'project': project, 'workspace': ws, 'guess': guess})


@login_required
def automation_discovery(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    if not ws.app_types:
        return redirect('automation_app_types', pk=pk)
    summary = discovery.summarize(project)
    summary_text = discovery.render_text(summary)
    if request.method == 'POST':
        ws.manual_notes = request.POST.get('manual_notes', '').strip()[:8000]
        ws.discovery_summary = summary_text
        ws.discovery_done = True
        if not ws.is_stack_configured:
            rec = architect.recommend_for_app_types(ws.app_types)
            ws.framework, ws.language = rec['framework'], rec['language']
            ws.test_runner, ws.architecture_pattern = rec['test_runner'], rec['architecture_pattern']
            ws.reporting_tool = rec['reporting_tool']
            ArchitectureDecision.objects.create(
                workspace=ws, title=f"{rec['framework']} + {rec['language']} stack",
                chosen=f"{rec['framework']} / {rec['language']} / {rec['test_runner']}",
                reasoning=rec['reasoning'], alternatives=rec['alternatives'], limitations=rec['limitations'])
        ws.save(update_fields=['manual_notes', 'discovery_summary', 'discovery_done', 'framework', 'language',
                               'test_runner', 'architecture_pattern', 'reporting_tool'])
        if not scaffold.project_dir(ws).exists():
            scaffold.write_to_disk(ws)
        return redirect('automation_mentor', pk=pk)
    return render(request, 'autotesting/discovery.html', {
        'project': project, 'workspace': ws, 'summary': summary, 'summary_text': summary_text,
    })


@login_required
def mentor(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    if ws.mode != 'mentor':
        return redirect('automation_workspace', pk=pk)
    if not ws.app_types:
        return redirect('automation_app_types', pk=pk)
    if not ws.discovery_done:
        return redirect('automation_discovery', pk=pk)

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'set_level':
            level = request.POST.get('level')
            if level in dict(AutomationWorkspace.PROGRAMMING_LEVELS):
                MentorMessage.objects.create(workspace=ws, user=request.user, role='user',
                                              content=dict(AutomationWorkspace.PROGRAMMING_LEVELS)[level])
                ws.programming_level = level
                ws.save(update_fields=['programming_level'])
        elif action == 'submit_practice':
            lesson = get_object_or_404(Lesson, pk=request.POST.get('lesson_id'))
            if lesson.practice_type == 'file':
                resolved_file = lesson.practice_file.replace('{slug}', scaffold._slug(project.name))
                MentorMessage.objects.create(workspace=ws, user=request.user, role='user',
                                              content=f'I updated {resolved_file} — please check.',
                                              level=lesson.level, topic=lesson.topic)
            ok, feedback = mentor_engine.complete_practice(ws, lesson)
            MentorMessage.objects.create(workspace=ws, user=request.user, role='mentor', content=feedback,
                                          level=ws.mentor_level, topic=lesson.topic)
        return redirect('automation_mentor', pk=pk)

    history = list(ws.messages.all())
    lesson = None

    if not ws.programming_level:
        if not history:
            MentorMessage.objects.create(
                workspace=ws, user=request.user, role='mentor',
                content=mentor_engine.greeting(ws) + '\n\nFirst, tell me about your programming background.')
            history = list(ws.messages.all())
    else:
        lesson = mentor_engine.current_lesson(ws)
        if lesson and not MentorMessage.objects.filter(workspace=ws, role='mentor', topic=lesson.topic).exists():
            MentorMessage.objects.create(
                workspace=ws, user=request.user, role='mentor',
                content=f'{lesson.topic}\n\n{lesson.explanation}\n\nYour practice task:\n{lesson.practice_task}',
                level=lesson.level, topic=lesson.topic)
            history = list(ws.messages.all())
        elif lesson is None and not MentorMessage.objects.filter(workspace=ws, role='mentor',
                                                                   content__startswith='MENTOR_CLEAR').exists() \
                and not MentorMessage.objects.filter(workspace=ws, role='mentor',
                                                       content__icontains='still being prepared').exists():
            MentorMessage.objects.create(workspace=ws, user=request.user, role='mentor',
                                          content=mentor_engine.all_done_message(ws))
            history = list(ws.messages.all())

    practice_file_resolved = ''
    if lesson and lesson.practice_type == 'file':
        practice_file_resolved = lesson.practice_file.replace('{slug}', scaffold._slug(project.name))

    project_dir = scaffold.project_dir(ws)
    return render(request, 'autotesting/mentor.html', {
        'project': project, 'workspace': ws, 'messages_log': history,
        'programming_levels': AutomationWorkspace.PROGRAMMING_LEVELS,
        'lesson': lesson, 'practice_file_resolved': practice_file_resolved,
        'has_project': project_dir.exists(), 'files': ide.list_files(project_dir),
        'default_python': execution.default_python_path(ws),
    })


@login_required
@require_POST
def recommend(request, pk):
    """Automation by Self: rule-based AI Architect stack recommendation (instant, no LLM call)."""
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    return JsonResponse({'ok': True, 'recommendation': architect.recommend(ws)})


@login_required
@require_POST
def apply_stack(request, pk):
    """Automation by Self: save the chosen (or recommended, then possibly edited) stack + its ADR."""
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    ws.framework = request.POST.get('framework', '').strip()[:50]
    ws.language = request.POST.get('language', '').strip()[:50]
    ws.test_runner = request.POST.get('test_runner', '').strip()[:50]
    ws.architecture_pattern = request.POST.get('architecture_pattern', '').strip()[:50]
    ws.reporting_tool = request.POST.get('reporting_tool', '').strip()[:50]
    ws.save()
    reasoning = request.POST.get('reasoning', '').strip()
    if reasoning:
        ArchitectureDecision.objects.create(
            workspace=ws, title=f'{ws.framework} + {ws.language} stack', chosen=f'{ws.framework} / {ws.language} / {ws.test_runner}',
            reasoning=reasoning, alternatives=request.POST.get('alternatives', '').strip(),
            limitations=request.POST.get('limitations', '').strip(),
        )
    messages.success(request, 'Automation stack saved.')
    return redirect('automation_workspace', pk=pk)


@login_required
def architecture(request, pk):
    """Architecture Builder: preview + generate the real project skeleton for the chosen stack."""
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    if not ws.is_stack_configured:
        messages.warning(request, 'Choose or recommend a stack first.')
        return redirect('automation_workspace', pk=pk)

    if request.method == 'POST' and request.POST.get('action') == 'generate':
        out_dir = scaffold.write_to_disk(ws)
        messages.success(request, f'Project skeleton written to {out_dir}')
        return redirect('automation_architecture', pk=pk)

    files = scaffold.generate_files(ws)
    out_dir = scaffold.project_dir(ws)
    return render(request, 'autotesting/architecture.html', {
        'project': project, 'workspace': ws, 'files': files,
        'out_dir': out_dir, 'already_generated': out_dir.exists(),
    })


@login_required
def recorder_page(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    env = ws.environment or project.api_environments.first()
    session = ws.recordings.order_by('-started_at').first()
    return render(request, 'autotesting/recorder.html', {
        'project': project, 'workspace': ws, 'session': session,
        'default_url': (env.base_url if env else '') or '',
        'profile_available': bool(default_chrome_profile()), 'cdp_ready': cdp_ready(),
    })


@login_required
@require_POST
def recorder_start(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    url = request.POST.get('app_url', '').strip()
    if not url.startswith(('http://', 'https://')):
        return JsonResponse({'ok': False, 'error': 'Enter the application URL, starting with http:// or https://.'}, status=400)
    try:
        session = recorder.start_recording(ws, request.user, url, use_profile=request.POST.get('use_profile') == 'on')
    except QmError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'session_id': session.pk})


@login_required
def recorder_actions(request, pk, session_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    session = get_object_or_404(RecordedSession, pk=session_id, workspace=ws)
    actions = [{'seq': a.seq, 'kind': a.kind, 'at': a.at.strftime('%H:%M:%S'), 'data': a.data}
               for a in session.actions.all()]
    return JsonResponse({'ok': True, 'status': session.status, 'error': session.error, 'actions': actions})


@login_required
@require_POST
def recorder_stop(request, pk, session_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    get_object_or_404(RecordedSession, pk=session_id, workspace=ws)
    recorder.stop_recording(session_id)
    return JsonResponse({'ok': True})


@login_required
def codegen_preview(request, pk, session_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    session = get_object_or_404(RecordedSession, pk=session_id, workspace=ws)
    if not session.actions.filter(kind='ui', data__action__in=codegen.INTERACTION_KINDS).exists():
        messages.warning(request, 'This recording has no clicks/inputs to generate code from yet — only page navigation was captured.')
        return redirect('automation_recorder', pk=pk)

    if request.method == 'POST' and request.POST.get('action') == 'generate':
        out_dir = codegen.write_to_disk(ws, session)
        messages.success(request, f'Generated code written to {out_dir}')
        return redirect('automation_codegen', pk=pk, session_id=session_id)

    files = codegen.build(session)
    out_dir = scaffold.project_dir(ws)
    return render(request, 'autotesting/codegen.html', {
        'project': project, 'workspace': ws, 'session': session, 'files': files, 'out_dir': out_dir,
    })


@login_required
def execution_page(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    runs = ws.runs.all()[:10]
    return render(request, 'autotesting/execution.html', {
        'project': project, 'workspace': ws, 'runs': runs,
        'default_python': execution.default_python_path(ws), 'project_dir': scaffold.project_dir(ws),
    })


@login_required
@require_POST
def execution_start(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    python_path = request.POST.get('python_path', '').strip() or execution.default_python_path(ws)
    command = request.POST.get('command', 'pytest')
    try:
        run = execution.start_run(ws, python_path, command=command)
    except execution.ExecutionError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'run_id': run.pk})


@login_required
def execution_status(request, pk, run_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    run = get_object_or_404(ExecutionRun, pk=run_id, workspace=ws)
    results = [{'name': r.name, 'outcome': r.outcome, 'duration_ms': r.duration_ms, 'message': r.message}
               for r in run.results.all()]
    return JsonResponse({'ok': True, 'status': run.status, 'error': run.error, 'passed': run.passed,
                         'failed': run.failed, 'skipped': run.skipped, 'output': run.output, 'results': results})


@login_required
def code_studio(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    project_dir = scaffold.project_dir(ws)
    return render(request, 'autotesting/ide.html', {
        'project': project, 'workspace': ws, 'has_project': project_dir.exists(),
        'files': ide.list_files(project_dir), 'project_dir': project_dir,
        'default_python': execution.default_python_path(ws),
        'messages_log': ws.assistant_messages.all()[:200],
        'open_path': request.GET.get('open', ''),
    })


@login_required
def ide_file(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    try:
        content = ide.read_file(scaffold.project_dir(ws), request.GET.get('path', ''))
    except ide.PathError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'content': content})


@login_required
@require_POST
def ide_file_save(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    try:
        ide.write_file(scaffold.project_dir(ws), request.POST.get('path', ''), request.POST.get('content', ''))
    except ide.PathError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True})


@login_required
@require_POST
def ide_chat(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    message = request.POST.get('message', '').strip()
    file_path = request.POST.get('file_path', '').strip()
    file_content = request.POST.get('file_content', '')
    if not message:
        return JsonResponse({'ok': False, 'error': 'Type a question first.'}, status=400)
    history = list(ws.assistant_messages.order_by('created_at'))[-20:]
    AssistantMessage.objects.create(workspace=ws, user=request.user, role='user', file_path=file_path, content=message)
    try:
        reply = ai.assistant_reply(history, message, file_path=file_path, file_content=file_content)
    except ai.AIError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    AssistantMessage.objects.create(workspace=ws, user=request.user, role='assistant', file_path=file_path, content=reply)
    return JsonResponse({'ok': True, 'reply': reply})


# ---------------------------------------------------------------------------
# "Automation Testing by Self" — Object Repository (PSW UI Test Studio
# architecture: scan -> locators -> name-based test building -> fallback).
# ---------------------------------------------------------------------------

@login_required
def repo_home(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    env = ws.environment or project.api_environments.first()
    pages = list(ws.repo_pages.prefetch_related('elements__locators').all())
    for page in pages:
        for el in page.elements.all():
            el.locator_rows = [{'strategy': l.strategy, 'value': l.value, 'match_count': l.match_count,
                               'code': to_code(l.strategy, l.value)} for l in el.locators.all()]
    return render(request, 'autotesting/repository.html', {
        'project': project, 'workspace': ws, 'pages': pages,
        'default_url': (env.base_url if env else '') or '',
        'testcases': ws.repo_testcases.all(),
    })


@login_required
@require_POST
def repo_scan_start(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    page_name = request.POST.get('page_name', '').strip()[:120]
    url = request.POST.get('url', '').strip()
    if not page_name:
        return JsonResponse({'ok': False, 'error': 'Give this page a name.'}, status=400)
    if not url.startswith(('http://', 'https://')):
        return JsonResponse({'ok': False, 'error': 'Enter the page URL, starting with http:// or https://.'}, status=400)
    try:
        session = scan.start_scan(ws, request.user, page_name, url)
    except QmError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'session_id': session.pk})


@login_required
def repo_scan_status(request, pk, session_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    session = get_object_or_404(ScanSession, pk=session_id, workspace=ws)
    findings = [{'id': f.pk, 'name': f.name, 'type': f.type, 'confidence': f.confidence,
                'snippet': f.snippet,
                'locators': [{'strategy': l['strategy'], 'value': l['value'], 'match_count': l.get('match_count', 0),
                             'code': to_code(l['strategy'], l['value'])} for l in f.locators]}
               for f in session.findings.all()]
    return JsonResponse({'ok': True, 'status': session.status, 'error': session.error,
                         'page_name': session.page_name, 'findings': findings})


@login_required
@require_POST
def repo_scan_save(request, pk, session_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    session = get_object_or_404(ScanSession, pk=session_id, workspace=ws)
    selected_ids = [int(i) for i in request.POST.getlist('selected') if i.isdigit()]
    name_overrides = {}
    for key, value in request.POST.items():
        if key.startswith('name_') and value.strip():
            name_overrides[int(key[len('name_'):])] = value
    page, created = scan.save_findings(session, selected_ids, name_overrides)
    messages.success(request, f'Saved {created} element(s) to page "{page.name}".')
    return redirect('automation_repository', pk=pk)


@login_required
@require_POST
def repo_element_delete(request, pk, element_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    element = get_object_or_404(RepoElement, pk=element_id, page__workspace=ws)
    element.delete()
    return redirect('automation_repository', pk=pk)


@login_required
@require_POST
def repo_element_rename(request, pk, element_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    element = get_object_or_404(RepoElement, pk=element_id, page__workspace=ws)
    name = request.POST.get('name', '').strip()[:120]
    if not name:
        return JsonResponse({'ok': False, 'error': 'Name cannot be empty.'}, status=400)
    if RepoElement.objects.filter(page=element.page, name=name).exclude(pk=element.pk).exists():
        return JsonResponse({'ok': False, 'error': f'"{element.page.name}" already has an element named "{name}".'}, status=400)
    element.name = name
    element.save(update_fields=['name'])
    return JsonResponse({'ok': True, 'name': name})


@login_required
@require_POST
def repo_testcase_create(request, pk):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    name = request.POST.get('name', '').strip()[:150]
    if not name:
        messages.error(request, 'Give the test case a name.')
        return redirect('automation_repository', pk=pk)
    tc = RepoTestCase.objects.create(workspace=ws, name=name)
    return redirect('automation_repo_builder', pk=pk, tc_id=tc.pk)


@login_required
def repo_builder(request, pk, tc_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    tc = get_object_or_404(RepoTestCase, pk=tc_id, workspace=ws)
    pages = ws.repo_pages.prefetch_related('elements').all()
    return render(request, 'autotesting/repo_builder.html', {
        'project': project, 'workspace': ws, 'testcase': tc, 'pages': pages,
        'steps': tc.steps.select_related('page', 'element', 'element__page').all(),
        'actions': RepoTestStep.ACTIONS, 'runs': tc.runs.all()[:10],
    })


@login_required
@require_POST
def repo_step_add(request, pk, tc_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    tc = get_object_or_404(RepoTestCase, pk=tc_id, workspace=ws)
    action = request.POST.get('action', '')
    if action not in dict(RepoTestStep.ACTIONS):
        messages.error(request, 'Choose a valid action.')
        return redirect('automation_repo_builder', pk=pk, tc_id=tc_id)
    next_order = (tc.steps.aggregate(Max('order'))['order__max'] or 0) + 1
    step = RepoTestStep(testcase=tc, order=next_order, action=action,
                        value=request.POST.get('value', '').strip()[:500])
    if action == 'goto':
        step.page = get_object_or_404(RepoPage, pk=request.POST.get('page_id'), workspace=ws)
    else:
        element_id = request.POST.get('element_id')
        if not element_id:
            messages.error(request, 'Choose an element for this step.')
            return redirect('automation_repo_builder', pk=pk, tc_id=tc_id)
        step.element_id = element_id
    step.save()
    return redirect('automation_repo_builder', pk=pk, tc_id=tc_id)


@login_required
@require_POST
def repo_step_delete(request, pk, tc_id, step_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    tc = get_object_or_404(RepoTestCase, pk=tc_id, workspace=ws)
    tc.steps.filter(pk=step_id).delete()
    return redirect('automation_repo_builder', pk=pk, tc_id=tc_id)


@login_required
@require_POST
def repo_run_start(request, pk, tc_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    tc = get_object_or_404(RepoTestCase, pk=tc_id, workspace=ws)
    try:
        run = repo_runner.start_run(ws, tc)
    except QmError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'run_id': run.pk})


@login_required
def repo_run_status(request, pk, tc_id, run_id):
    project = get_object_or_404(Project, pk=pk)
    ws = get_object_or_404(AutomationWorkspace, project=project)
    run = get_object_or_404(RepoRun, pk=run_id, workspace=ws, testcase_id=tc_id)
    results = [{'order': r.order, 'description': r.description, 'status': r.status,
               'locator_used': r.locator_used, 'fallback_used': r.fallback_used,
               'error': r.error, 'duration_ms': r.duration_ms}
              for r in run.results.all()]
    return JsonResponse({'ok': True, 'status': run.status, 'error': run.error, 'results': results})
