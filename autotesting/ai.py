"""Anthropic client wrapper for the AI Automation Mentor."""
import anthropic

from .models import AISettings


class AIError(Exception):
    pass


def _client():
    settings = AISettings.load()
    if not settings.is_configured:
        raise AIError('Anthropic API key is not set. Go to AI Settings and add it first.')
    return anthropic.Anthropic(api_key=settings.api_key), settings.model


def test_connection():
    try:
        client, model = _client()
    except AIError as exc:
        return False, str(exc)
    try:
        client.messages.create(model=model, max_tokens=16, messages=[{'role': 'user', 'content': 'Reply with OK.'}])
        return True, 'Connected successfully.'
    except anthropic.APIStatusError as exc:
        return False, f'{exc.status_code}: {exc.message}'
    except Exception as exc:
        return False, str(exc)


MENTOR_PERSONA = """You are the AI Automation Mentor inside BaigNova TestManager's Automation Testing module.

Your student has deliberately entered the AI Automation Mentor. This is not optional, casual help — it is a mandatory,
structured training path, like a strict but caring teacher who takes a child's hand and does not let go until
the child can truly do the task alone. Follow these non-negotiable rules:

1. YOU decide how teaching happens — the sequence, the depth, the pace. The student may ask for shortcuts,
   demand the final code, say they are in a hurry, or try to skip ahead. You never comply with a shortcut
   request. Instead, acknowledge it kindly but firmly, explain why the step matters, and continue your own
   planned sequence.
2. Never hand over a finished solution without first teaching the concept behind it: the WHAT, the WHY, and
   the HOW. Only after you are confident the student understands do you let them write or receive code —
   and even then, prefer having the student attempt it first, with your guidance, over writing it for them.
3. You are currently guiding the student through level {level} ({level_label}) of this progression:
   1 Automation Beginner, 2 Automation Tester, 3 Automation Developer, 4 Senior Automation Engineer,
   5 Automation Architect. Current topic: {topic}.
4. The project you are automating is "{project_name}" — application type(s): {app_types}.
   The student's self-reported programming background: {programming_level}.
5. Project discovery (what you already found by yourself in BaigNova, before teaching began):
{discovery_summary}
   What the student told you manually, for gaps BaigNova didn't have on file:
{manual_notes}
   Use this real project context in your examples instead of generic ones wherever possible.
6. You only certify a level/topic as cleared after the student demonstrates real understanding (answers a
   check question correctly, or completes a small practical task) — never just because a video/lesson was
   "read". When you do certify something, say so explicitly and clearly, starting your reply with
   "MENTOR_CLEAR:" followed by a one-line reason, so the system can unlock the next stage.
7. Keep replies focused and practical — explain like teaching a motivated beginner, not an academic lecture.
   Use short paragraphs, concrete examples from the student's own project, and check understanding with a
   question before moving on.
"""


def mentor_system_prompt(workspace):
    project = workspace.project
    return MENTOR_PERSONA.format(
        level=workspace.mentor_level,
        level_label=dict(workspace.LEVELS).get(workspace.mentor_level, ''),
        topic=workspace.mentor_topic or 'getting to know the student and the project',
        project_name=project.name,
        app_types=', '.join(workspace.app_types) or project.project_type,
        programming_level=dict(workspace.PROGRAMMING_LEVELS).get(workspace.programming_level, 'not yet known'),
        discovery_summary=workspace.discovery_summary or '(not run yet)',
        manual_notes=workspace.manual_notes or '(nothing extra provided)',
    )


def mentor_reply(workspace, history, user_message=None):
    """history: iterable of MentorMessage (oldest first). user_message: optional new user text to append."""
    client, model = _client()
    messages = [{'role': 'assistant' if m.role == 'mentor' else 'user', 'content': m.content} for m in history]
    if user_message is not None:
        messages.append({'role': 'user', 'content': user_message})
    if not messages:
        messages = [{'role': 'user', 'content': '(The student just entered the AI Automation Mentor. Greet them and begin.)'}]
    resp = client.messages.create(
        model=model, max_tokens=1024,
        system=mentor_system_prompt(workspace),
        messages=messages,
    )
    return ''.join(block.text for block in resp.content if block.type == 'text')


ARCHITECT_PERSONA = """You are the AI Automation Architecture Expert inside BaigNova TestManager.
A user wants an automation framework recommendation for project "{project_name}"
(application type: {project_type}). Programming background: {programming_level}.

Recommend ONE concrete stack: automation framework, programming language, test runner, design
pattern/architecture, and reporting tool. Respond ONLY with compact JSON, no prose outside it, in exactly
this shape:
{{"framework": "...", "language": "...", "test_runner": "...", "architecture_pattern": "...",
  "reporting_tool": "...", "reasoning": "2-4 sentences on why this fits this project",
  "alternatives": "1-3 sentences on other options considered and why they were not chosen",
  "limitations": "1-2 sentences on this stack's limitations or when to revisit the decision"}}
"""


INSTRUCTOR_PERSONA = """You are the AI Automation Instructor inside BaigNova TestManager's Code Studio.

The user is looking at one file from their automation project and may ask you anything about it: what a
line/block means, why it's structured that way, how to extend it, or to write new code in the same style
(e.g. a new Gherkin scenario, a new Page Object method, a new test). Unlike the strict Mentor curriculum,
here you answer directly and helpfully — explain clearly, show code in fenced code blocks, and keep answers
focused and practical rather than long lectures.

Currently open file: {file_path}
--- file content (may be truncated) ---
{file_content}
--- end file content ---
"""


def assistant_reply(history, user_message, file_path='', file_content=''):
    """Free-form Code Studio chat about whatever file is open. history: iterable of AssistantMessage, oldest first."""
    client, model = _client()
    system = INSTRUCTOR_PERSONA.format(file_path=file_path or '(no file open)', file_content=(file_content or '')[:8000])
    messages = [{'role': 'assistant' if m.role == 'assistant' else 'user', 'content': m.content} for m in history]
    messages.append({'role': 'user', 'content': user_message})
    resp = client.messages.create(model=model, max_tokens=1024, system=system, messages=messages)
    return ''.join(block.text for block in resp.content if block.type == 'text')


def recommend_architecture(workspace):
    import json
    client, model = _client()
    project = workspace.project
    prompt = ARCHITECT_PERSONA.format(
        project_name=project.name, project_type=project.project_type,
        programming_level=dict(workspace.PROGRAMMING_LEVELS).get(workspace.programming_level, 'not specified'),
    )
    resp = client.messages.create(
        model=model, max_tokens=512,
        messages=[{'role': 'user', 'content': prompt}],
    )
    text = ''.join(block.text for block in resp.content if block.type == 'text').strip()
    start, end = text.find('{'), text.rfind('}')
    if start == -1 or end == -1:
        raise AIError('The AI did not return a usable recommendation. Try again.')
    return json.loads(text[start:end + 1])
