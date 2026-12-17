from django.contrib.auth.models import User
from django.db import models

from projects.models import Project


class AISettings(models.Model):
    """Anthropic API key used by the AI Automation Mentor (one row)."""
    api_key = models.CharField('Anthropic API key', max_length=255, blank=True)
    model = models.CharField('Model', max_length=100, default='claude-sonnet-4-5')
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        return cls.objects.order_by('pk').first() or cls()

    @property
    def is_configured(self):
        return bool(self.api_key)

    @property
    def masked_key(self):
        return ('•' * 10 + self.api_key[-4:]) if self.api_key else ''


class AutomationWorkspace(models.Model):
    """One automation setup per Test Management project."""
    MODES = [('mentor', 'AI Automation Mentor'), ('direct', 'Automation by Self')]
    PROGRAMMING_LEVELS = [
        ('none', "I don't know programming"),
        ('basic', 'I know basic programming'),
        ('experienced', 'I have programming experience'),
    ]
    LEVELS = [
        (1, 'Automation Beginner'),
        (2, 'Automation Tester'),
        (3, 'Automation Developer'),
        (4, 'Senior Automation Engineer'),
        (5, 'Automation Architect'),
    ]

    APP_TYPES = [
        ('Web', 'Web Application'), ('Mobile', 'Mobile Application'), ('Desktop', 'Desktop Application'),
        ('API', 'API / Backend Service'), ('PWA', 'Progressive Web App (PWA)'),
        ('Hybrid', 'Hybrid / Cross-Platform'), ('Embedded', 'Embedded / IoT'),
        ('AI_ML', 'AI / Machine Learning'),
    ]

    # "Automation Testing by Self" asks this same kind of question with its own vocabulary (not the
    # Mentor path's APP_TYPES above) — kept separate since the two lists genuinely differ.
    PROJECT_TYPES = [
        ('Website', 'Website'), ('WebApp', 'Web Application'), ('Mobile', 'Mobile Application'),
        ('Desktop', 'Desktop Application'), ('API', 'API / Backend'), ('PWA', 'PWA'),
        ('Embedded', 'Embedded / IoT'), ('Specialized', 'Specialized Applications'),
    ]

    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name='automation_workspace')
    mode = models.CharField(max_length=10, choices=MODES, blank=True)
    direct_project_types = models.JSONField(default=list, blank=True,
                                            help_text='"Automation Testing by Self": what kind of project is this (one or more).')
    app_config_done = models.BooleanField(default=False,
        help_text='True once the per-type Application Configuration (Step 2) has been saved at least once.')
    environment = models.ForeignKey('apitesting.Environment', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='automation_workspaces',
                                    help_text='Which of this project\'s environments automation runs against.')
    app_types = models.JSONField(default=list, blank=True, help_text='One or more of Web/Mobile/Desktop for this automation effort.')
    programming_level = models.CharField(max_length=20, choices=PROGRAMMING_LEVELS, blank=True)

    discovery_done = models.BooleanField(default=False)
    discovery_summary = models.TextField(blank=True, help_text='What the Mentor found by itself in BaigNova for this project.')
    manual_notes = models.TextField(blank=True, help_text="What the user told the Mentor manually (gaps BaigNova didn't have).")

    mentor_locked = models.BooleanField(
        default=False,
        help_text="True once the user has committed to the AI Automation Mentor's mandatory path.")
    mentor_level = models.PositiveSmallIntegerField(choices=LEVELS, default=1)
    mentor_topic = models.CharField(max_length=120, blank=True)
    mentor_cleared = models.BooleanField(
        default=False,
        help_text='True only once the mentor itself certifies the user ready to leave guided mode.')

    framework = models.CharField(max_length=50, blank=True)
    language = models.CharField(max_length=50, blank=True)
    test_runner = models.CharField(max_length=50, blank=True)
    architecture_pattern = models.CharField(max_length=50, blank=True)
    reporting_tool = models.CharField(max_length=50, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def direct_project_types_display(self):
        labels = dict(self.PROJECT_TYPES)
        return ', '.join(labels.get(c, c) for c in self.direct_project_types)

    @property
    def is_stack_configured(self):
        return bool(self.framework and self.language)

    @property
    def mode_chosen(self):
        return bool(self.mode)

    def __str__(self):
        return f'Automation workspace · {self.project.name}'


class AppConfig(models.Model):
    """"Automation Testing by Self" Step 2: one application-type-specific configuration form per
    selected type (Website/WebApp share one schema, Specialized has its own sub-type). Non-secret
    fields live in `data`; password/token/secret fields are Fernet-encrypted into `secrets` and are
    never sent back to the browser in plain text (see autotesting/crypto.py)."""
    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='app_configs')
    project_type = models.CharField(max_length=20, choices=AutomationWorkspace.PROJECT_TYPES)
    data = models.JSONField(default=dict, blank=True)
    secrets = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('workspace', 'project_type')]
        ordering = ['project_type']

    def __str__(self):
        return f'{self.workspace} · {self.get_project_type_display()}'


class ArchitectureDecision(models.Model):
    """One Architecture Decision Record: what the mentor recommended and why."""
    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='decisions')
    title = models.CharField(max_length=200)
    requirements = models.TextField(blank=True)
    chosen = models.CharField(max_length=200)
    alternatives = models.TextField(blank=True, help_text='Other options considered and why they were not chosen.')
    reasoning = models.TextField(blank=True)
    limitations = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class ExecutionRun(models.Model):
    """One command run (pytest or a preset terminal command) against a workspace's generated project folder."""
    STATUSES = [('running', 'Running'), ('completed', 'Completed'), ('error', 'Error')]

    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='runs')
    command = models.CharField(max_length=30, default='pytest')
    python_path = models.CharField(max_length=500)
    status = models.CharField(max_length=10, choices=STATUSES, default='running')
    output = models.TextField(blank=True)
    error = models.CharField(max_length=500, blank=True)
    passed = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    skipped = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']


class ExecutionResult(models.Model):
    """One test's outcome within an ExecutionRun."""
    run = models.ForeignKey(ExecutionRun, on_delete=models.CASCADE, related_name='results')
    name = models.CharField(max_length=300)
    outcome = models.CharField(max_length=10)     # passed / failed / error / skipped
    duration_ms = models.PositiveIntegerField(default=0)
    message = models.TextField(blank=True)

    class Meta:
        ordering = ['id']


class AssistantMessage(models.Model):
    """One message in the Code Studio's free-form AI chat (separate from the structured Mentor curriculum)."""
    ROLES = [('user', 'User'), ('assistant', 'Assistant')]

    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='assistant_messages')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    role = models.CharField(max_length=10, choices=ROLES)
    file_path = models.CharField(max_length=500, blank=True)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class RecordedSession(models.Model):
    """One Browser Recorder session: a browser window opened on the project's app while the user works in it."""
    STATUSES = [('starting', 'Starting'), ('running', 'Running'), ('stopped', 'Stopped'), ('error', 'Error')]

    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='recordings')
    app_url = models.CharField(max_length=500)
    use_profile = models.BooleanField(default=False)
    status = models.CharField(max_length=10, choices=STATUSES, default='starting')
    error = models.CharField(max_length=500, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)


class RecordedAction(models.Model):
    """One thing captured during a RecordedSession: a UI action, an API call, or an info note."""
    session = models.ForeignKey(RecordedSession, on_delete=models.CASCADE, related_name='actions')
    seq = models.PositiveIntegerField()
    kind = models.CharField(max_length=10)        # ui / api / info
    at = models.DateTimeField()
    data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['seq']
        indexes = [models.Index(fields=['session', 'seq'])]


class Lesson(models.Model):
    """One rule-based curriculum step the Mentor teaches, in a fixed order per level.

    Every lesson ends in a mandatory hands-on practice task, not a quiz: either editing a real file
    in the student's own generated project (checked by looking for a required marker in that file),
    or writing a short reflection applying the concept to their own project (checked for real effort,
    not graded for correctness — that needs the LLM, which is off for now).
    """
    PRACTICE_TYPES = [('file', 'Edit a real file'), ('reflect', 'Write a reflection')]

    level = models.PositiveSmallIntegerField(choices=AutomationWorkspace.LEVELS)
    order = models.PositiveSmallIntegerField()
    topic = models.CharField(max_length=120)
    explanation = models.TextField()
    practice_type = models.CharField(max_length=10, choices=PRACTICE_TYPES, default='reflect')
    practice_task = models.TextField(blank=True, default='', help_text='What the student must actually do before moving on.')
    practice_file = models.CharField(max_length=200, blank=True,
                                     help_text="Relative path in the generated project (may contain '{slug}' for the project-name-derived file).")
    practice_pattern = models.CharField(max_length=200, blank=True,
                                        help_text='Exact substring that must appear in practice_file once the task is done.')
    hint = models.TextField(blank=True, help_text="Shown when the student's practice submission doesn't pass yet.")
    source_note = models.CharField(max_length=200, blank=True, help_text='Which reference book/material this is grounded in.')

    class Meta:
        ordering = ['level', 'order']
        unique_together = [('level', 'order')]

    def __str__(self):
        return f'L{self.level}.{self.order} {self.topic}'


class MentorProgress(models.Model):
    """Per-workspace progress on one Lesson."""
    STATUSES = [('attempted', 'Attempted'), ('cleared', 'Cleared')]

    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='progress')
    lesson = models.ForeignKey(Lesson, on_delete=models.CASCADE, related_name='progress')
    status = models.CharField(max_length=10, choices=STATUSES, default='attempted')
    attempts = models.PositiveSmallIntegerField(default=0)
    cleared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [('workspace', 'lesson')]


class MentorMessage(models.Model):
    """One message in the Mentor <-> user conversation for a workspace."""
    ROLES = [('mentor', 'Mentor'), ('user', 'User')]

    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='messages')
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=ROLES)
    content = models.TextField()
    level = models.PositiveSmallIntegerField(null=True, blank=True)
    topic = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


# ---------------------------------------------------------------------------
# "Automation Testing by Self" — Object Repository (ported architecture from
# the PSW UI Test Studio reference project: scan -> locators -> name-based
# test building -> fallback -> self-heal). Trimmed v1: no sections/components/
# healing_mode/screenshots yet — those are later phases.
# ---------------------------------------------------------------------------

class RepoPage(models.Model):
    """One page of the app-under-test, identified by a name the user gave it."""
    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='repo_pages')
    name = models.CharField(max_length=120)
    url = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('workspace', 'name')]
        ordering = ['name']

    def __str__(self):
        return self.name


class RepoElement(models.Model):
    """One saved element on a RepoPage, referenced by NAME from test steps."""
    page = models.ForeignKey(RepoPage, on_delete=models.CASCADE, related_name='elements')
    name = models.CharField(max_length=120)
    type = models.CharField(max_length=40, blank=True)
    confidence = models.CharField(max_length=10, default='Medium')
    fingerprint = models.JSONField(default=dict, blank=True)
    snippet = models.CharField(max_length=300, blank=True)
    box = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('page', 'name')]
        ordering = ['name']

    def __str__(self):
        return f'{self.page.name} / {self.name}'

    @property
    def active_locators(self):
        return self.locators.filter(active=True).order_by('order')


class RepoLocator(models.Model):
    """One strategy/value pair for finding a RepoElement, in fallback order."""
    element = models.ForeignKey(RepoElement, on_delete=models.CASCADE, related_name='locators')
    order = models.PositiveSmallIntegerField(default=1)
    strategy = models.CharField(max_length=20)
    value = models.TextField()
    match_count = models.PositiveSmallIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ['order']


class ScanSession(models.Model):
    """One "Scan this page" run: opens a browser on a URL and collects candidate elements."""
    STATUSES = [('starting', 'Starting'), ('running', 'Running'), ('completed', 'Completed'), ('error', 'Error')]

    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='scan_sessions')
    page_name = models.CharField(max_length=120)
    url = models.CharField(max_length=500)
    status = models.CharField(max_length=10, choices=STATUSES, default='starting')
    error = models.CharField(max_length=500, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)


class ScanFinding(models.Model):
    """One candidate element found by a ScanSession, awaiting review before it becomes a RepoElement."""
    session = models.ForeignKey(ScanSession, on_delete=models.CASCADE, related_name='findings')
    name = models.CharField(max_length=120)
    type = models.CharField(max_length=40, blank=True)
    confidence = models.CharField(max_length=10, blank=True)
    locators = models.JSONField(default=list, blank=True)
    fingerprint = models.JSONField(default=dict, blank=True)
    box = models.JSONField(default=dict, blank=True)
    snippet = models.CharField(max_length=300, blank=True)
    selected = models.BooleanField(default=True)

    class Meta:
        ordering = ['id']


class RepoTestCase(models.Model):
    """A no-code test case: an ordered list of RepoTestStep, each referencing a RepoElement by name."""
    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='repo_testcases')
    name = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class RepoTestStep(models.Model):
    ACTIONS = [
        ('goto', 'Go to page'), ('click', 'Click'), ('fill', 'Fill text'), ('select', 'Select option'),
        ('check', 'Check'), ('uncheck', 'Uncheck'),
        ('assert_visible', 'Assert visible'), ('assert_text', 'Assert text equals'),
    ]

    testcase = models.ForeignKey(RepoTestCase, on_delete=models.CASCADE, related_name='steps')
    order = models.PositiveSmallIntegerField(default=1)
    action = models.CharField(max_length=20, choices=ACTIONS)
    page = models.ForeignKey(RepoPage, on_delete=models.SET_NULL, null=True, blank=True, related_name='goto_steps')
    element = models.ForeignKey(RepoElement, on_delete=models.SET_NULL, null=True, blank=True, related_name='steps')
    value = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ['order']

    def describe(self):
        if self.action == 'goto':
            return f'Go to "{self.page.name if self.page else "?"}"'
        target = self.element.name if self.element else '?'
        if self.action == 'fill':
            return f'Fill "{target}" with "{self.value}"'
        if self.action == 'select':
            return f'Select "{self.value}" in "{target}"'
        if self.action == 'assert_text':
            return f'Assert "{target}" text equals "{self.value}"'
        return f'{self.get_action_display()} "{target}"'


class RepoRun(models.Model):
    """One run of a RepoTestCase using the ported Resolver (fallback-aware, headed Playwright)."""
    STATUSES = [('running', 'Running'), ('completed', 'Completed'), ('error', 'Error')]

    workspace = models.ForeignKey(AutomationWorkspace, on_delete=models.CASCADE, related_name='repo_runs')
    testcase = models.ForeignKey(RepoTestCase, on_delete=models.CASCADE, related_name='runs')
    status = models.CharField(max_length=10, choices=STATUSES, default='running')
    error = models.CharField(max_length=500, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']


class RepoStepResult(models.Model):
    """One step's outcome within a RepoRun."""
    run = models.ForeignKey(RepoRun, on_delete=models.CASCADE, related_name='results')
    order = models.PositiveSmallIntegerField()
    description = models.CharField(max_length=300)
    status = models.CharField(max_length=10)   # pass / fail / error
    locator_used = models.CharField(max_length=300, blank=True)
    fallback_used = models.BooleanField(default=False)
    error = models.CharField(max_length=500, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['order']
