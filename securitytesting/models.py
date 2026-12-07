from datetime import timedelta

from django.contrib.auth.models import User
from django.db import models, transaction
from django.utils import timezone

from projects.models import Project

from . import rules

CHOICE = lambda values: [(v, v) for v in values]       # noqa: E731


class SecConfig(models.Model):
    """The scoring and remediation settings of one project. Empty = the documented defaults of rules.DEFAULT_CONFIG."""
    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name='sec_config')
    settings = models.JSONField(default=dict, blank=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def for_project(cls, project):
        row = cls.objects.filter(project=project).first()
        return rules.full_config(row.settings if row else None)


class Coded(models.Model):
    """A record with a readable per-project number: SR-001, TP-001, SF-001."""
    PREFIX = 'X'
    code = models.CharField(max_length=20, blank=True, db_index=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self.code:
            with transaction.atomic():
                last = type(self).objects.filter(project=self.project).count()
                taken = set(type(self).objects.filter(project=self.project).values_list('code', flat=True))
                n = last + 1
                while f'{self.PREFIX}-{n:03d}' in taken:
                    n += 1
                self.code = f'{self.PREFIX}-{n:03d}'
        super().save(*args, **kwargs)


class SecRequirement(Coded):
    PREFIX = 'SR'
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_requirements')
    title = models.CharField(max_length=300)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=40, blank=True)
    priority = models.CharField(max_length=10, default='Medium')
    acceptance = models.TextField('Acceptance criteria', blank=True)
    module = models.CharField(max_length=150, blank=True)
    source = models.CharField('Source document', max_length=300, blank=True)
    owner = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=15, default='Draft')
    approval = models.CharField(max_length=15, default='Pending')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['code']


class SecTarget(models.Model):
    """Something that is allowed to be tested, with the proof that someone with authority said so."""
    KINDS = [('web', 'Web application URL'), ('api', 'API base URL'), ('endpoint', 'API endpoint'), ('database', 'Database'),
             ('server', 'Server / hostname'), ('cloud', 'Cloud resource'), ('container', 'Container registry'), ('repo', 'Source code repository')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_targets')
    kind = models.CharField(max_length=10)
    name = models.CharField(max_length=200)
    location = models.CharField('URL / host / path', max_length=500)
    environment = models.CharField(max_length=12, default='QA')
    owner = models.CharField(max_length=150, blank=True)
    window = models.CharField('Allowed testing window', max_length=200, blank=True)
    excluded = models.TextField('Excluded paths', blank=True)
    limits = models.CharField('Scan limits', max_length=300, blank=True)
    authorization = models.TextField('Authorization record', blank=True)       # who allowed it, ticket / email reference
    authorized_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    authorized_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['kind', 'name']

    @property
    def kind_name(self):
        return dict(self.KINDS).get(self.kind, self.kind)

    @property
    def authorized(self):
        return self.authorized_at is not None

    @property
    def production(self):
        return self.environment == 'Production'

    @property
    def authorization_state(self):
        if self.authorized:
            return 'Authorized'
        return 'Not authorized' + (' (production is off by default)' if self.production else '')


class SecScanProfile(models.Model):
    TYPES = ['Passive Scan', 'Active Scan', 'Authenticated Scan', 'Unauthenticated Scan', 'API Security Scan', 'Full Security Assessment',
             'Quick Security Scan', 'Compliance Scan']
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_profiles')
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=30)
    rate_limit = models.CharField('Rate limit (requests per second)', max_length=40, blank=True)
    excluded = models.TextField('Excluded endpoints', blank=True)
    auth = models.CharField('Authentication', max_length=200, blank=True)
    timeout = models.CharField('Timeout (seconds)', max_length=40, blank=True)
    intensity = models.CharField('Scan intensity', max_length=10, default='Low')
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']


class SecTestPlan(Coded):
    PREFIX = 'TP'
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_plans')
    name = models.CharField(max_length=200)
    environment = models.CharField(max_length=12, default='QA')
    testing_type = models.CharField(max_length=40, blank=True)
    scope = models.TextField(blank=True)
    targets = models.ManyToManyField(SecTarget, blank=True, related_name='plans')
    requirements = models.ManyToManyField(SecRequirement, blank=True, related_name='plans')
    approach = models.TextField(blank=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    tester = models.CharField('Assigned security tester', max_length=150, blank=True)
    approval = models.CharField(max_length=15, default='Pending')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['code']


class SecPolicy(models.Model):
    KINDS = ['Password policy', 'Authentication policy', 'Authorization policy', 'Session policy', 'Data encryption policy', 'API security policy',
             'Secure configuration policy', 'Vulnerability remediation policy', 'Risk acceptance policy']
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_policies')
    kind = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True)
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['kind', 'title']


class SecFinding(Coded):
    PREFIX = 'SF'
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_findings')
    title = models.CharField(max_length=300)
    area = models.CharField(max_length=15, default='web')
    environment = models.CharField(max_length=12, default='QA')
    asset = models.CharField('Asset (URL, API, server, database or code)', max_length=500, blank=True)
    target = models.ForeignKey(SecTarget, on_delete=models.SET_NULL, null=True, blank=True, related_name='findings')
    owasp = models.CharField('OWASP category', max_length=80, blank=True)
    cwe = models.CharField(max_length=20, blank=True)
    cve = models.CharField(max_length=30, blank=True)
    severity = models.CharField(max_length=10, default='Medium')
    cvss = models.DecimalField('CVSS score', max_digits=3, decimal_places=1, null=True, blank=True)
    exploitability = models.PositiveSmallIntegerField(null=True, blank=True)
    exposure = models.PositiveSmallIntegerField(null=True, blank=True)
    criticality = models.PositiveSmallIntegerField(null=True, blank=True)
    risk = models.DecimalField('Risk score', max_digits=3, decimal_places=1, null=True, blank=True)      # derived by rules.risk_score
    module = models.CharField(max_length=150, blank=True)
    description = models.TextField(blank=True)
    impact = models.TextField('Business impact', blank=True)
    remediation = models.TextField('Recommended remediation', blank=True)
    source = models.CharField(max_length=40, default='Manual')
    status = models.CharField(max_length=20, default='New')
    assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='sec_assigned')
    due_date = models.DateField(null=True, blank=True)
    defect_ref = models.CharField('Defect / ticket', max_length=200, blank=True)
    duplicate_of = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='duplicates')
    reason = models.TextField('Justification of the last decision', blank=True)
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    reported_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    scan = models.ForeignKey('SecScan', on_delete=models.SET_NULL, null=True, blank=True, related_name='findings')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']

    @property
    def is_open(self):
        return self.status in rules.OPEN

    @property
    def overdue(self):
        return self.is_open and self.due_date is not None and self.due_date < timezone.localdate()

    @property
    def risk_level(self):
        return rules.risk_level(float(self.risk)) if self.risk is not None else None

    @property
    def area_name(self):
        return rules.AREA_NAMES.get(self.area, self.area)

    @property
    def next_statuses(self):
        return rules.TRANSITIONS.get(self.status, [])

    def recalculate(self, cfg=None):
        cfg = cfg or SecConfig.for_project(self.project)
        score = rules.risk_score(self.severity, self.exploitability, self.exposure, self.criticality, cfg)
        self.risk = None if score is None else score

    def default_due(self, cfg=None):
        cfg = cfg or SecConfig.for_project(self.project)
        return timezone.localdate() + timedelta(days=int(cfg['remediation_days'].get(self.severity, 30)))


class SecEvidence(models.Model):
    """Proof for a finding. The text is cleaned of secrets before it is saved: a stored secret cannot be shown."""
    finding = models.ForeignKey(SecFinding, on_delete=models.CASCADE, related_name='evidence')
    kind = models.CharField(max_length=20, default='Note')
    title = models.CharField(max_length=200)
    content = models.TextField(blank=True)
    redactions = models.PositiveIntegerField(default=0)
    added_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']


class SecFindingHistory(models.Model):
    """Every change of a finding: who, when, what. This is also the audit trail."""
    finding = models.ForeignKey(SecFinding, on_delete=models.CASCADE, related_name='history')
    action = models.CharField(max_length=40)
    old = models.CharField(max_length=60, blank=True)
    new = models.CharField(max_length=60, blank=True)
    note = models.TextField(blank=True)
    by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['at', 'id']


class SecRetest(models.Model):
    finding = models.ForeignKey(SecFinding, on_delete=models.CASCADE, related_name='retests')
    passed = models.BooleanField()
    note = models.TextField(blank=True)
    by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['at', 'id']


class SecLinkScan(models.Model):
    """One broken-link check of a web application. The password is used for the run only and is never saved."""
    STATUSES = ['Running', 'Completed', 'Stopped', 'Failed', 'Interrupted']
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_linkscans')
    start_url = models.CharField(max_length=500)
    login_url = models.CharField(max_length=500, blank=True)
    username = models.CharField(max_length=150, blank=True)
    max_pages = models.PositiveIntegerField(default=200)
    include_external = models.BooleanField(default=False)
    verify_ssl = models.BooleanField(default=True)
    status = models.CharField(max_length=12, default='Running')
    message = models.CharField(max_length=300, blank=True)
    current = models.CharField(max_length=500, blank=True)
    logged_in = models.BooleanField(default=False)
    pages = models.PositiveIntegerField(default=0)
    links = models.PositiveIntegerField(default=0)
    broken = models.PositiveIntegerField(default=0)
    stop_requested = models.BooleanField(default=False)
    started_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']

    @property
    def running(self):
        return self.status == 'Running'


class SecLinkResult(models.Model):
    scan = models.ForeignKey(SecLinkScan, on_delete=models.CASCADE, related_name='results')
    url = models.CharField(max_length=1000)
    kind = models.CharField(max_length=12)
    status_code = models.PositiveIntegerField(null=True, blank=True)
    error = models.CharField(max_length=250, blank=True)
    reason = models.CharField(max_length=250, blank=True)
    broken = models.BooleanField(default=False)
    skipped = models.CharField(max_length=250, blank=True)
    redirected_to = models.CharField(max_length=1000, blank=True)
    found_on = models.CharField(max_length=1000, blank=True)
    count = models.PositiveIntegerField(default=1)
    text = models.CharField(max_length=150, blank=True)
    ms = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-broken', 'url']


class SecScan(models.Model):
    """One run of a built-in scanner. Passwords are never stored, only what was checked and what was found."""
    KINDS = [('web', 'Web security scan'), ('ports', 'Port & service scan'), ('source', 'Source code, secrets & dependency scan'),
             ('sqli', 'SQL injection tester')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_scans')
    kind = models.CharField(max_length=10)
    target = models.ForeignKey(SecTarget, on_delete=models.SET_NULL, null=True, blank=True, related_name='scans')
    location = models.CharField(max_length=500, blank=True)           # the exact URL, host or folder that was scanned
    params = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, default='Running')
    message = models.CharField(max_length=300, blank=True)
    checks = models.JSONField(default=list, blank=True)
    issues = models.PositiveIntegerField(default=0)
    created_findings = models.PositiveIntegerField(default=0)
    known_findings = models.PositiveIntegerField(default=0)
    stop_requested = models.BooleanField(default=False)
    started_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']

    @property
    def kind_name(self):
        return dict(self.KINDS).get(self.kind, self.kind)

    @property
    def running(self):
        return self.status == 'Running'

    @property
    def counts(self):
        out = {'pass': 0, 'fail': 0, 'notrun': 0}
        for c in self.checks:
            key = c['result'].replace(' ', '')
            if key in out:
                out[key] += 1
        return out


class SecRepeaterLog(models.Model):
    """One manually built and sent request (like Burp Repeater) and its response. Secrets in headers/body are redacted before saving."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='sec_repeater_logs')
    method = models.CharField(max_length=10, default='GET')
    url = models.CharField(max_length=1000)
    request_headers = models.TextField(blank=True)
    request_body = models.TextField(blank=True)
    ok = models.BooleanField(default=False)
    status_code = models.PositiveIntegerField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    response_headers = models.TextField(blank=True)
    response_body = models.TextField(blank=True)
    response_truncated = models.BooleanField(default=False)
    logged_in = models.BooleanField(default=False)
    ms = models.PositiveIntegerField(default=0)
    by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
