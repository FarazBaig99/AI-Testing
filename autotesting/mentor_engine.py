"""Rule-based AI Automation Mentor engine — no LLM call, pure curriculum + state machine.

The Mentor is strict and mandatory: a student cannot skip a lesson or jump ahead. 'file' lessons end
in a real hands-on task — edit a real file in the student's own generated project; only a passing
check (a required marker found in that file) clears the lesson. 'reflect' (conceptual) lessons have
no task to fake-grade without an LLM, so they just require reading before moving to the next one.
"""
from django.utils import timezone

from . import curriculum, scaffold
from .models import Lesson, MentorProgress


def greeting(workspace):
    project = workspace.project
    app_types = ' + '.join(workspace.app_types) or project.project_type
    discovery_line = ''
    if workspace.discovery_done:
        discovery_line = (
            f"\n\nI already looked through BaigNova for \"{project.name}\" before we started — "
            "see the Project Discovery summary above this chat for exactly what I found and what you told me."
        )
    stack_line = ''
    if workspace.is_stack_configured:
        decision = workspace.decisions.order_by('-created_at').first()
        stack_line = (
            f"\n\nBased on your project ({app_types}), I'm recommending: {workspace.framework} + {workspace.language} "
            f"+ {workspace.test_runner}, {workspace.architecture_pattern}, reporting with {workspace.reporting_tool}."
        )
        if decision:
            stack_line += f"\nWhy: {decision.reasoning}"
        stack_line += "\n(You'll build this for real, step by step, as we go — recorded as an Architecture Decision Record.)"
    return (
        f"Welcome. I am your AI Automation Mentor for \"{project.name}\" ({app_types}).\n\n"
        "You have entered the AI Automation Mentor — this path is mandatory. I decide the sequence and pace; there is no "
        "'skip' button, and I will not hand you finished code before you understand the reasoning behind it. "
        "I only move you forward once you have genuinely understood a step, not just read it."
        f"{discovery_line}{stack_line}\n\n"
        "Let's begin at Level 1: Automation Beginner."
    )


def current_lesson(workspace):
    """The next lesson the student must clear, or None if everything authored so far is cleared."""
    curriculum.sync_lessons()
    cleared_ids = set(MentorProgress.objects.filter(workspace=workspace, status='cleared')
                       .values_list('lesson_id', flat=True))
    while True:
        lesson = (Lesson.objects.filter(level=workspace.mentor_level)
                  .exclude(pk__in=cleared_ids).order_by('order').first())
        if lesson:
            return lesson
        # every authored lesson in this level is cleared — level up if the next level has content
        if workspace.mentor_level < 5 and Lesson.objects.filter(level=workspace.mentor_level + 1).exists():
            workspace.mentor_level += 1
            workspace.save(update_fields=['mentor_level'])
            continue
        if workspace.mentor_level == 5:
            if not workspace.mentor_cleared:
                workspace.mentor_cleared = True
                workspace.save(update_fields=['mentor_cleared'])
        return None


def all_done_message(workspace):
    if workspace.mentor_cleared:
        return ("MENTOR_CLEAR: You have cleared every lesson currently authored, up to Automation Architect. "
                "Direct tools are now unlocked for this project. More advanced lessons will be added over time.")
    return ("You have cleared every lesson currently authored for this level. The next level's lessons are "
            "still being prepared — check back soon. For now, you may continue exploring on your own.")


def check_practice(workspace, lesson):
    """Returns (ok: bool, feedback: str). 'file' lessons verify a real marker exists in a real file;
    'reflect' lessons have nothing left to check without an LLM, so reading them is enough."""
    if lesson.practice_type == 'file':
        project_dir = scaffold.project_dir(workspace)
        rel = lesson.practice_file.replace('{slug}', scaffold._slug(workspace.project.name))
        path = project_dir / rel
        if not path.exists():
            return False, (f'I can\'t find "{rel}" yet. Generate the project skeleton first '
                           '(Architecture Builder), then make this change there.')
        content = path.read_text(encoding='utf-8', errors='replace')
        if lesson.practice_pattern in content:
            return True, f'Found it in "{rel}" — nicely done.'
        return False, f'I looked in "{rel}" but didn\'t find it yet. {lesson.hint}'
    return True, f'"{lesson.topic}" read.'


def complete_practice(workspace, lesson):
    """Checks the lesson; only clears + advances on a pass. Returns (ok, feedback)."""
    ok, feedback = check_practice(workspace, lesson)
    progress, _ = MentorProgress.objects.get_or_create(workspace=workspace, lesson=lesson)
    progress.attempts += 1
    if ok:
        progress.status = 'cleared'
        progress.cleared_at = timezone.now()
    progress.save()
    if not ok:
        return False, feedback

    next_lesson = current_lesson(workspace)
    if next_lesson is None:
        return True, feedback  # all_done_message is posted separately by the view
    if next_lesson.level != lesson.level:
        feedback += f" Level up! You are now at Level {next_lesson.level}: {workspace.get_mentor_level_display()}."
    return True, feedback + " Moving to the next topic."
