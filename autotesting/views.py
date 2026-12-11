from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from projects.models import Project

from dbtesting.qm_session import QmError, cdp_ready, default_chrome_profile

from . import ai, architect, codegen, discovery, execution, ide, mentor_engine, recorder, scaffold
from .models import (AISettings, ArchitectureDecision, AssistantMessage, AutomationWorkspace, ExecutionRun, Lesson,
                     MentorMessage, RecordedSession)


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
    return render(request, 'autotesting/direct.html', {
        'project': project, 'workspace': ws,
        'decisions': ws.decisions.order_by('-created_at'),
    })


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
    env = project.api_environments.first() if hasattr(project, 'api_environments') else None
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
