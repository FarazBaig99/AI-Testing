import re
import uuid

from django.contrib.auth.models import User
from django.db import models

from projects.models import Project


BASE_URL_VAR = '{{baseUrl}}'


def url_key(name):
    """Variable name of an environment URL: "Application client" -> applicationClientUrl, "Base URL" -> baseUrl."""
    words = re.findall(r'[A-Za-z0-9]+', name or '')
    key = ''.join(w.capitalize() for w in words)
    key = key[:1].lower() + key[1:] if key else 'url'
    if not key.lower().endswith('url'):
        key += 'Url'
    if key.lower() == 'baseurl':
        key = 'baseUrl'
    return key


class Environment(models.Model):
    """A deployment of the project's APIs (QA, UAT, Prod...). It holds one or more URLs (hosts), e.g. QA has
    .../application-client and .../backoffice-client; APIs, modules and collection URLs live inside one."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='api_environments')
    name = models.CharField(max_length=100)
    base_url = models.URLField('Base URL', max_length=500, blank=True)      # = the default URL ({{baseUrl}})
    variables = models.JSONField(default=list, blank=True)    # [{key, value, enabled}] for {{name}} and pm.environment
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        unique_together = ('project', 'name')

    def __str__(self):
        return self.name

    def url_vars(self):
        """{{variable}} -> URL for every URL of the environment; the default one is also {{baseUrl}}."""
        out = {}
        if self.base_url:
            out['baseUrl'] = self.base_url.rstrip('/')
        for u in self.urls.all():
            out.setdefault(u.key, u.url.rstrip('/'))
        return out

    def resolve(self, text):
        """Replace {{baseUrl}} and the other URL variables with this environment's URLs."""
        if not isinstance(text, str):
            return text
        for key, url in self.url_vars().items():
            text = text.replace('{{' + key + '}}', url)
        return text

    def relativize(self, url):
        """https://env-host/api/x -> {{baseUrl}}/api/x (default URL) or {{otherUrl}}/api/x when the URL belongs to
        one of this environment's URLs; the longest matching URL wins."""
        pairs = sorted(self.url_vars().items(), key=lambda kv: -len(kv[1]))
        default = self.base_url.rstrip('/')
        for key, base in pairs:
            if url == base or url.startswith(base + '/'):
                var = 'baseUrl' if base == default else key
                return '{{' + var + '}}' + url[len(base):]
        return url


class EnvironmentUrl(models.Model):
    """One host of an environment, used as {{key}} in requests (the default one also as {{baseUrl}})."""
    environment = models.ForeignKey(Environment, on_delete=models.CASCADE, related_name='urls')
    name = models.CharField(max_length=100)
    key = models.CharField(max_length=60)
    url = models.URLField(max_length=500)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        unique_together = [('environment', 'name'), ('environment', 'key')]

    def __str__(self):
        return f'{self.name}: {self.url}'

    def make_default(self):
        self.environment.urls.exclude(pk=self.pk).update(is_default=False)
        self.is_default = True
        self.save(update_fields=['is_default'])
        self.environment.base_url = self.url.rstrip('/')
        self.environment.save(update_fields=['base_url'])


class CollectionSource(models.Model):
    """A live API documentation URL (Scalar, OpenAPI/Swagger, Postman) configured for an environment."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='api_sources')
    environment = models.ForeignKey(Environment, on_delete=models.CASCADE, null=True, related_name='sources')
    url = models.URLField(max_length=500)
    is_active = models.BooleanField(default=False)
    auth_header = models.CharField(max_length=500, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return self.url


class ApiFolder(models.Model):
    """A module of API test cases, one per collection tag / folder."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='api_folders')
    environment = models.ForeignKey(Environment, on_delete=models.CASCADE, null=True, related_name='folders')
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        unique_together = ('environment', 'name')

    def __str__(self):
        return self.name


class ApiTestCase(models.Model):
    METHOD_CHOICES = [(m, m) for m in ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS']]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='api_test_cases')
    environment = models.ForeignKey(Environment, on_delete=models.CASCADE, null=True, related_name='test_cases')
    folder = models.ForeignKey(ApiFolder, on_delete=models.CASCADE, related_name='test_cases')
    # METHOD + path template, e.g. "GET /api/v1/holidays/{id}" - used to match APIs on re-sync
    endpoint_key = models.CharField(max_length=600)
    name = models.CharField(max_length=600)
    summary = models.CharField(max_length=600, blank=True)
    method = models.CharField(max_length=10, choices=METHOD_CHOICES)
    path = models.CharField(max_length=500)
    url = models.CharField(max_length=1000)
    content_type = models.CharField(max_length=100, blank=True)
    headers = models.JSONField(default=dict, blank=True)
    path_params = models.JSONField(default=dict, blank=True)
    query_params = models.JSONField(default=dict, blank=True)
    body = models.TextField(blank=True)
    expected_status = models.PositiveIntegerField(default=200)
    fingerprint = models.CharField(max_length=64, blank=True)
    # what the API Testing builder saved for this API (params, headers, auth, body, scripts...); empty = as synced
    spec = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, default='not_run',
                              choices=[('not_run', 'Not Run'), ('pass', 'Pass'), ('fail', 'Fail')])
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['folder__name', 'id']
        unique_together = ('environment', 'endpoint_key')

    def __str__(self):
        return self.name

    @property
    def code(self):
        return f'TC-{self.pk}'


class ImportSession(models.Model):
    """Parsed collection waiting on the Review screen before it is applied to the project."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='api_import_sessions')
    environment = models.ForeignKey(Environment, on_delete=models.CASCADE, null=True)
    source = models.ForeignKey(CollectionSource, on_delete=models.SET_NULL, null=True, blank=True)
    source_label = models.CharField(max_length=500)
    endpoints = models.JSONField(default=list)
    return_to = models.CharField(max_length=500, blank=True)   # page to return to after the import is applied
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


# ---------- API Workspace (Postman-style) ----------

BODY_MODES = [('none', 'none'), ('form-data', 'form-data'), ('urlencoded', 'x-www-form-urlencoded'),
              ('raw', 'raw'), ('binary', 'binary'), ('graphql', 'GraphQL')]
RAW_LANGUAGES = [('text', 'Text'), ('javascript', 'JavaScript'), ('json', 'JSON'), ('html', 'HTML'), ('xml', 'XML')]


class ApiCollection(models.Model):
    """A named set of requests; may hold APIs of several projects and environments."""
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    variables = models.JSONField(default=list, blank=True)    # pm.collectionVariables
    pre_request_script = models.TextField(blank=True)         # runs before every request of the collection
    test_script = models.TextField(blank=True)                # runs after every response of the collection
    position = models.PositiveIntegerField(default=0)         # manual order in the sidebar (drag to reorder)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['position', 'name', 'id']

    def __str__(self):
        return self.name

    def tree(self):
        """{children: [{folder, children, requests}], requests, total}: the folders of each level first, then its
        own requests, like the sidebar shows them."""
        folders, requests_ = list(self.folders.all()), list(self.requests.all())
        by_parent, by_folder = {}, {}
        for f in folders:
            by_parent.setdefault(f.parent_id, []).append(f)
        for r in requests_:
            by_folder.setdefault(r.folder_id, []).append(r)

        def node(folder):
            return {'folder': folder, 'children': [node(f) for f in by_parent.get(folder.pk, [])],
                    'requests': by_folder.get(folder.pk, [])}
        return {'children': [node(f) for f in by_parent.get(None, [])], 'requests': by_folder.get(None, []),
                'total': len(requests_)}

    def ordered_requests(self):
        """Every request in tree order (what a collection run follows)."""
        out = []

        def walk(node):
            for child in node['children']:
                walk(child)
            out.extend(node['requests'])
        walk(self.tree())
        return out


class CollectionFolder(models.Model):
    """A folder inside a collection (folders can be nested), holding saved requests."""
    collection = models.ForeignKey(ApiCollection, on_delete=models.CASCADE, related_name='folders')
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='children')
    name = models.CharField(max_length=200)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['position', 'id']

    def __str__(self):
        return self.name


class CollectionRequest(models.Model):
    """A saved request inside a collection (optionally inside one of its folders). Starts as a copy of a synced
    API; edits never touch the API."""
    collection = models.ForeignKey(ApiCollection, on_delete=models.CASCADE, related_name='requests')
    folder = models.ForeignKey(CollectionFolder, on_delete=models.CASCADE, null=True, blank=True, related_name='requests')
    project = models.ForeignKey(Project, on_delete=models.CASCADE, null=True, blank=True, related_name='+')
    environment = models.ForeignKey(Environment, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    source = models.ForeignKey(ApiTestCase, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    name = models.CharField(max_length=600)
    method = models.CharField(max_length=10, default='GET')
    url = models.CharField(max_length=2000)
    params = models.JSONField(default=list, blank=True)      # [{key, value, enabled}]
    headers = models.JSONField(default=list, blank=True)     # [{key, value, enabled}]
    auth = models.JSONField(default=dict, blank=True)        # {type: none|bearer|basic|apikey, ...}
    body_mode = models.CharField(max_length=20, choices=BODY_MODES, default='none')
    raw_language = models.CharField(max_length=20, choices=RAW_LANGUAGES, default='json')
    body = models.TextField(blank=True)                      # raw body
    form_data = models.JSONField(default=list, blank=True)   # [{key, value, type: text|file, enabled}]
    urlencoded = models.JSONField(default=list, blank=True)  # [{key, value, enabled}]
    graphql_query = models.TextField(blank=True)
    graphql_variables = models.TextField(blank=True)
    pre_request_script = models.TextField(blank=True)
    test_script = models.TextField(blank=True)               # post-response script (pm.test ...)
    verify_ssl = models.BooleanField(default=True)
    # None: the synced API's expected status, else any 2xx
    expected_status = models.PositiveIntegerField(null=True, blank=True)
    position = models.PositiveIntegerField(default=0)
    last_status = models.PositiveIntegerField(null=True, blank=True)
    last_ms = models.PositiveIntegerField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']

    def __str__(self):
        return self.name


# ---------- Collection runner, schedules and mail ----------

RUN_KINDS = [('functional', 'Functional'), ('performance', 'Performance')]


class MailSettings(models.Model):
    """SMTP server used for run reports (one row)."""
    host = models.CharField('SMTP host', max_length=255, blank=True)
    port = models.PositiveIntegerField('Port', default=587)
    security = models.CharField(max_length=10, default='tls',
                                choices=[('tls', 'STARTTLS'), ('ssl', 'SSL/TLS'), ('none', 'None')])
    username = models.CharField(max_length=255, blank=True)
    password = models.CharField(max_length=255, blank=True)
    from_email = models.CharField('From address', max_length=255, blank=True)
    site_url = models.CharField('BaigNova URL (for report links)', max_length=255, default='http://127.0.0.1:8000')
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        return cls.objects.order_by('pk').first() or cls()

    @property
    def is_configured(self):
        return bool(self.host and (self.from_email or self.username))

    @property
    def masked_password(self):
        return '•' * 8 if self.password else ''


class IntegrationSettings(models.Model):
    """Defect trackers (ClickUp / Jira) and the CI/CD trigger token (one row)."""
    clickup_token = models.CharField('ClickUp API token', max_length=255, blank=True)
    clickup_list_id = models.CharField('ClickUp list id', max_length=64, blank=True)
    jira_url = models.CharField('Jira URL', max_length=255, blank=True)
    jira_email = models.CharField('Jira e-mail', max_length=255, blank=True)
    jira_token = models.CharField('Jira API token', max_length=255, blank=True)
    jira_project_key = models.CharField('Jira project key', max_length=32, blank=True)
    jira_issue_type = models.CharField('Jira issue type', max_length=64, default='Bug')
    ci_token = models.CharField('CI/CD trigger token', max_length=128, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        return cls.objects.order_by('pk').first() or cls()

    @property
    def clickup_ready(self):
        return bool(self.clickup_token and self.clickup_list_id)

    @property
    def jira_ready(self):
        return bool(self.jira_url and self.jira_email and self.jira_token and self.jira_project_key)


class RunSchedule(models.Model):
    FREQUENCIES = [('interval', 'Every N minutes'), ('hourly', 'Hourly'), ('daily', 'Daily'),
                   ('weekly', 'Weekly'), ('cron', 'Cron expression')]
    EMAIL_WHEN = [('always', 'After every run'), ('failure', 'Only when it fails'), ('never', 'Do not email')]

    collection = models.ForeignKey(ApiCollection, on_delete=models.CASCADE, related_name='schedules')
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=20, choices=RUN_KINDS, default='functional')
    config = models.JSONField(default=dict, blank=True)       # same options as a manual run
    frequency = models.CharField(max_length=10, choices=FREQUENCIES, default='daily')
    interval_minutes = models.PositiveIntegerField(default=60)
    minute = models.PositiveIntegerField(default=0)           # hourly: minute past the hour
    time = models.TimeField(null=True, blank=True)            # daily / weekly
    weekdays = models.JSONField(default=list, blank=True)     # weekly: 0=Mon .. 6=Sun
    cron = models.CharField(max_length=100, blank=True)
    emails = models.TextField(blank=True)
    email_when = models.CharField(max_length=10, choices=EMAIL_WHEN, default='always')
    enabled = models.BooleanField(default=True)
    next_run_at = models.DateTimeField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class CollectionRun(models.Model):
    STATUSES = [('queued', 'Queued'), ('running', 'Running'), ('passed', 'Passed'), ('failed', 'Failed'),
                ('stopped', 'Stopped'), ('error', 'Error')]

    collection = models.ForeignKey(ApiCollection, on_delete=models.CASCADE, related_name='runs')
    schedule = models.ForeignKey(RunSchedule, on_delete=models.SET_NULL, null=True, blank=True, related_name='runs')
    kind = models.CharField(max_length=20, choices=RUN_KINDS, default='functional')
    trigger = models.CharField(max_length=10, default='manual', choices=[('manual', 'Manual'), ('schedule', 'Schedule')])
    status = models.CharField(max_length=10, choices=STATUSES, default='queued')
    config = models.JSONField(default=dict, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    stop_requested = models.BooleanField(default=False)
    emails = models.TextField(blank=True)
    email_when = models.CharField(max_length=10, default='always')
    email_status = models.CharField(max_length=500, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.collection} {self.kind} run #{self.pk}'

    @property
    def is_active(self):
        return self.status in ('queued', 'running')

    @property
    def duration_s(self):
        if not self.started_at:
            return None
        from django.utils import timezone
        return round(((self.finished_at or timezone.now()) - self.started_at).total_seconds(), 1)


class RunResult(models.Model):
    """One request sent during a functional run."""
    run = models.ForeignKey(CollectionRun, on_delete=models.CASCADE, related_name='results')
    request = models.ForeignKey(CollectionRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    iteration = models.PositiveIntegerField(default=1)
    position = models.PositiveIntegerField(default=0)
    name = models.CharField(max_length=600)
    method = models.CharField(max_length=10)
    url = models.CharField(max_length=2000, blank=True)
    expected = models.CharField(max_length=20, blank=True)
    status_code = models.PositiveIntegerField(null=True, blank=True)
    ms = models.PositiveIntegerField(null=True, blank=True)
    size = models.PositiveIntegerField(null=True, blank=True)
    passed = models.BooleanField(default=False)
    error = models.TextField(blank=True)
    response_headers = models.JSONField(default=list, blank=True)
    response_body = models.TextField(blank=True)
    request_snapshot = models.JSONField(default=dict, blank=True)   # what was actually sent: {method, url, headers, body, auth}
    tests = models.JSONField(default=list, blank=True)       # [{name, passed, error}] from the scripts
    console = models.JSONField(default=list, blank=True)     # console.log lines of the scripts
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']


class ApiGlobals(models.Model):
    """Global variables (pm.globals) and the cookie jar, one row for the whole workspace."""
    variables = models.JSONField(default=list, blank=True)
    cookies = models.JSONField(default=list, blank=True)     # cookie jar, like Postman's (per domain)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        return cls.objects.order_by('pk').first() or cls.objects.create()


class AuthProfile(models.Model):
    """One way of logging in to an environment before calling its APIs (e.g. Keycloak behind a session cookie).

    An environment can have several: "Application client", "Backoffice client", "Integration client"... Each keeps
    its own session cookies, and every request picks the one it needs (or the environment's default).
    """
    KINDS = [('none', 'No login'), ('keycloak', 'Keycloak / OpenID Connect login (session cookie)')]

    environment = models.ForeignKey(Environment, on_delete=models.CASCADE, related_name='auth_profiles')
    name = models.CharField(max_length=100, default='Default')
    is_default = models.BooleanField(default=False)   # used by requests that do not pick a login
    kind = models.CharField(max_length=20, choices=KINDS, default='none')
    login_url = models.CharField(max_length=1000, default='{{baseUrl}}/login')
    username = models.CharField(max_length=255, blank=True)
    password = models.CharField(max_length=255, blank=True)
    check_url = models.CharField('Login check URL', max_length=1000, blank=True)
    auto_relogin = models.BooleanField(default=True)
    verify_ssl = models.BooleanField(default=True)
    last_status = models.CharField(max_length=20, default='Never')
    last_message = models.TextField(blank=True)
    last_login_at = models.DateTimeField(null=True, blank=True)
    cookies = models.JSONField(default=list, blank=True)     # this login's own session cookies (per domain)

    class Meta:
        ordering = ['-is_default', 'name', 'id']
        constraints = [models.UniqueConstraint(fields=['environment', 'name'], name='apitesting_authprofile_env_name')]

    def __str__(self):
        return f'{self.environment} · {self.name}'

    @property
    def is_active(self):
        return self.kind == 'keycloak' and bool(self.username and self.password)


class SavedJwtConfig(models.Model):
    """A remembered Generate JWT "recipe" - algorithm, claims and where it was last saved as a variable - so a
    JWT that already works for a service can be reopened, tweaked and regenerated without retyping the claims
    every time. The secret / private key is never part of this: like the token itself, it is only ever used to
    sign and is never saved (see jwtgen.encode). Kept in sync by the Generate JWT tool's "Save variable" button,
    named after the variable it was saved as."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='jwt_configs')
    name = models.CharField(max_length=200)
    algorithm = models.CharField(max_length=20, default='HS256')
    kid = models.CharField(max_length=200, blank=True)
    sub = models.CharField(max_length=500, blank=True)
    iss = models.CharField(max_length=500, blank=True)
    aud = models.CharField(max_length=500, blank=True)
    exp_minutes = models.CharField(max_length=20, default='60')
    nbf_minutes = models.CharField(max_length=20, blank=True)
    include_iat = models.BooleanField(default=True)
    extra_claims = models.TextField(blank=True, default='{}')
    last_environment = models.ForeignKey(Environment, null=True, blank=True, on_delete=models.SET_NULL)
    last_scope = models.CharField(max_length=20, blank=True)   # 'environment' / 'project' / 'globals'
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        constraints = [models.UniqueConstraint(fields=['project', 'name'], name='apitesting_savedjwtconfig_project_name')]

    def __str__(self):
        return f'{self.project} · {self.name}'


class ProjectVariables(models.Model):
    """Project-level variables: {{name}} works in every environment of the project (between environment and globals)."""
    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name='api_variables')
    variables = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'project variables'

    def __str__(self):
        return f'{self.project} variables'

    @classmethod
    def for_project(cls, project):
        if project is None:
            return None
        return cls.objects.get_or_create(project=project)[0]


class ApiLov(models.Model):
    """An LOV category (ATAS style): {{name}} or {{alias}} is filled when a request is sent. It produces
    one of the listed values, a never-used unique value, a date, or a generated value (see lov.py)."""
    PRODUCES = [('defined', 'Defined values'), ('unique', 'Unique value'), ('date', 'Date'), ('generated', 'Generated value')]

    name = models.CharField(max_length=200, unique=True)
    aliases = models.TextField(blank=True)            # comma-separated other names, e.g. email, user_email
    description = models.TextField(blank=True)
    produces = models.CharField(max_length=20, choices=PRODUCES, default='defined')
    options = models.JSONField(default=dict, blank=True)
    values = models.JSONField(default=list, blank=True)   # the defined values, or the base values of a unique value
    enabled = models.BooleanField(default=True)
    state = models.JSONField(default=dict, blank=True)    # counters (sequence, sequential pick)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'LOV category'
        verbose_name_plural = 'LOV categories'

    def __str__(self):
        return self.name


class ApiLovUsedValue(models.Model):
    """A unique value already handed out by a category (per project), so it is never produced twice."""
    lov = models.ForeignKey(ApiLov, on_delete=models.CASCADE, related_name='used_values')
    project = models.ForeignKey(Project, on_delete=models.SET_NULL, null=True, blank=True, related_name='api_lov_used_values')
    value = models.CharField(max_length=600)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('lov', 'value')


class ApiLovDateFormat(models.Model):
    """A date format added to the library (the built-in ones live in lov.BUILTIN_DATE_FORMATS)."""
    name = models.CharField(max_length=100, unique=True)
    pattern = models.CharField(max_length=100)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class ApiParamType(models.Model):
    """A parameter's data type, learned once and reused: so Autofill knows next time that, say, `age`
    takes an integer and `email` takes an email. Keyed by the parameter name across the project.

    `intel` is what the "understanding brain" learned by watching real sends: observed length range,
    character set, a few known-good sample values, and the entity a `...Id` field refers to."""
    name = models.CharField(max_length=200, unique=True)
    data_type = models.CharField(max_length=30)
    intel = models.JSONField(default=dict, blank=True)   # {count, min_len, max_len, charset, samples[], entity}
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f'{self.name} = {self.data_type}'


class ApiEntityPool(models.Model):
    """Real ids an API hands out, learned from its list responses: the brain remembers that the cities API
    returns city ids, so Autofill can put a real city id into a `cityId` field instead of a random one."""
    entity = models.CharField(max_length=120, unique=True)      # normalized singular, e.g. 'city', 'country'
    source_url = models.CharField(max_length=2000, blank=True)
    values = models.JSONField(default=list, blank=True)         # [{id, label}], most recent response, capped
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['entity']

    def __str__(self):
        return f'{self.entity} ({len(self.values or [])} ids)'


class RequestRun(models.Model):
    """A saved snapshot of one send from the request builder: the full request and its response, so a past
    run can be reopened, its response read again, a variable extracted from it, or the exact request re-sent.
    (Collection runs are stored separately as CollectionRun / RunResult.)"""
    item = models.ForeignKey(CollectionRequest, on_delete=models.CASCADE, null=True, blank=True, related_name='run_history')
    case = models.ForeignKey(ApiTestCase, on_delete=models.CASCADE, null=True, blank=True, related_name='run_history')
    name = models.CharField(max_length=600, blank=True)
    environment = models.ForeignKey(Environment, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    spec = models.JSONField(default=dict, blank=True)         # the request that was sent (method, url, headers, body...)
    ok = models.BooleanField(default=False)                   # a response was received (even a 4xx/5xx)
    status_code = models.PositiveIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=200, blank=True)
    ms = models.PositiveIntegerField(null=True, blank=True)
    size = models.PositiveIntegerField(null=True, blank=True)
    response = models.JSONField(default=dict, blank=True)     # {status, reason, headers, body, login, auth, language...}
    tests = models.JSONField(default=list, blank=True)
    console = models.JSONField(default=list, blank=True)
    diagnosis = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)                      # transport error, when no response came back
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'run of {self.name or "request"} @ {self.created_at:%Y-%m-%d %H:%M:%S}'


# ---------- API Workflows (visual chaining of API calls) ----------

class ApiWorkflow(models.Model):
    """A visual workflow: a graph of API-call nodes joined by arrows. An arrow runs its target after its source
    and can carry data from the source's response into a variable the target uses. Runs stop on the first
    failing node by default (a node may override this)."""
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    collection = models.ForeignKey(ApiCollection, on_delete=models.SET_NULL, null=True, blank=True, related_name='workflows')
    environment = models.ForeignKey(Environment, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']

    def __str__(self):
        return self.name


class WorkflowNode(models.Model):
    """One API call on the canvas. It either points at a saved request (a CollectionRequest or a synced
    ApiTestCase) or is built inline. `spec` holds the inline / overridden request. x, y is its canvas position."""
    ON_FAIL = [('stop', 'Stop the run'), ('continue', 'Carry on')]
    workflow = models.ForeignKey(ApiWorkflow, on_delete=models.CASCADE, related_name='nodes')
    name = models.CharField(max_length=300, blank=True)
    source = models.ForeignKey(CollectionRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    case = models.ForeignKey(ApiTestCase, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    environment = models.ForeignKey(Environment, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    spec = models.JSONField(default=dict, blank=True)        # method, url, headers, body, auth, scripts ... (overrides)
    x = models.FloatField(default=60)
    y = models.FloatField(default=60)
    on_fail = models.CharField(max_length=10, choices=ON_FAIL, default='stop')
    is_start = models.BooleanField(default=False)            # a node with no incoming edge is a start; this pins one
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.name or f'node {self.pk}'


class WorkflowEdge(models.Model):
    """An arrow from one node to another: run order plus optional data mappings. Each mapping reads a value from
    the source node's response (a finder path like data.id) and writes it to a variable the target node uses."""
    workflow = models.ForeignKey(ApiWorkflow, on_delete=models.CASCADE, related_name='edges')
    source = models.ForeignKey(WorkflowNode, on_delete=models.CASCADE, related_name='out_edges')
    target = models.ForeignKey(WorkflowNode, on_delete=models.CASCADE, related_name='in_edges')
    mappings = models.JSONField(default=list, blank=True)    # [{from_path, to_var, scope}]

    class Meta:
        ordering = ['id']
        constraints = [models.UniqueConstraint(fields=['source', 'target'], name='uniq_workflow_edge')]


class WorkflowRun(models.Model):
    """One execution of a whole workflow, kept for the run history."""
    workflow = models.ForeignKey(ApiWorkflow, on_delete=models.CASCADE, related_name='runs')
    ok = models.BooleanField(default=False)
    passed = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    total_ms = models.PositiveIntegerField(default=0)
    results = models.JSONField(default=list, blank=True)     # per node: {node, name, status, request, response, tests, error}
    variables = models.JSONField(default=dict, blank=True)   # the values captured along the way
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


# ---------- RabbitMQ watching (RMQ Consumer Actions) ----------
# Watch-only: BaigNova never publishes to a queue or consumes (acks) a real message. It reads RabbitMQ's own
# management-API counters and its tracing-exchange copies, the same way PSW ATAS's RMQ Status / RMQ Consumer
# Actions do, so an XML/JSON call that is actually handled through RabbitMQ can be verified end to end.

class RmqConnection(models.Model):
    """How this environment's tests watch its broker. Two independent halves - fill in one or both:
    counters (RabbitMQ management HTTP API: did it arrive / get picked up / fail) and message content
    (RabbitMQ tracing exchange: what the message said). Neither needs any permission to publish or consume."""
    environment = models.OneToOneField(Environment, on_delete=models.CASCADE, related_name='rmq_connection')
    # counters: management HTTP API (user needs the "monitoring" tag, no queue permissions)
    console_url = models.CharField('Console address', max_length=500, blank=True)
    console_user = models.CharField(max_length=200, blank=True)
    console_password = models.CharField(max_length=255, blank=True)
    # message content: AMQP tracing (broker must have tracing switched on; user may only read the queues below)
    broker_host = models.CharField(max_length=255, blank=True)
    broker_port = models.PositiveIntegerField(default=5672)
    watch_user = models.CharField(max_length=200, blank=True)
    watch_password = models.CharField(max_length=255, blank=True)
    use_tls = models.BooleanField('Use TLS on the message port', default=False)
    # shared
    vhost = models.CharField('Virtual host', max_length=200, default='/')
    timeout_s = models.PositiveIntegerField('Timeout (s)', default=10)
    verify_cert = models.BooleanField("Check the broker's certificate", default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'RabbitMQ · {self.environment}'

    @property
    def has_counters(self):
        return bool(self.console_url and self.console_user)

    @property
    def has_tracing(self):
        return bool(self.broker_host and self.watch_user)


class RmqQueueMap(models.Model):
    """A queue a test can watch, named by its friendly name (what a test/trigger refers to) so the real queue
    can be renamed on the broker without touching any test. `path_contains` auto-attaches this queue's watch to
    any API call whose resolved URL contains that substring (e.g. "ffm" on a call to ".../xffmV4")."""
    environment = models.ForeignKey(Environment, on_delete=models.CASCADE, related_name='rmq_queues')
    name = models.CharField('Name tests use', max_length=200)
    queue_name = models.CharField('Queue on the broker', max_length=500)
    failures_queue = models.CharField('Failures go to', max_length=500, blank=True)
    path_contains = models.CharField('Fed by requests whose address contains', max_length=200, blank=True)
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        unique_together = ('environment', 'name')

    def __str__(self):
        return f'{self.name} ({self.queue_name})'

    @property
    def dlq(self):
        return self.failures_queue or f'{self.queue_name}.dlq'


class RmqWatchResult(models.Model):
    """What watching a queue around one API call found. Attached to whichever kind of send produced the call:
    a single workspace send (`request_run`) or one step of a collection run (`run_result`)."""
    STATUSES = [('passed', 'Passed'), ('failed', 'Failed'), ('no_message', 'No message'), ('error', 'Error')]

    queue_map = models.ForeignKey(RmqQueueMap, on_delete=models.SET_NULL, null=True, blank=True, related_name='watches')
    request_run = models.ForeignKey(RequestRun, on_delete=models.CASCADE, null=True, blank=True, related_name='rmq_watches')
    run_result = models.ForeignKey(RunResult, on_delete=models.CASCADE, null=True, blank=True, related_name='rmq_watches')
    status = models.CharField(max_length=20, choices=STATUSES, default='no_message')
    published_delta = models.IntegerField(default=0)
    picked_up_delta = models.IntegerField(default=0)
    acknowledged_delta = models.IntegerField(default=0)
    failures_delta = models.IntegerField(default=0)
    consumed_body = models.TextField(blank=True)      # the traced message, sensitive fields masked
    matched = models.BooleanField(default=False)      # consumed_body was correlated to this request's sent body
    consumed_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'RMQ watch · {self.queue_map} · {self.status}'
