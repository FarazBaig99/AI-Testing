from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models

from apitesting.models import Environment
from projects.models import Project

from . import metrics


class PerfTarget(models.Model):
    """One measurable performance target: an SLA (agreed with the business) or an SLO (the team's own objective), for
    the whole project, one API or one endpoint, optionally for one environment. The SLI (what was actually measured)
    comes from test runs, never from here. Editing an approved target makes a new version that needs approval again."""
    STATUSES = ['Draft', 'Approved']
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='perf_targets')
    environment = models.ForeignKey(Environment, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    level = models.CharField(max_length=3, default='SLA')
    scope = models.CharField(max_length=10, default='Project')
    endpoint = models.CharField(max_length=300, blank=True)          # "POST /api/v1/gha" (API / Endpoint) or the picked item's name
    metric = models.CharField(max_length=30)
    operator = models.CharField(max_length=2, default='le')           # le = at most, ge = at least
    value = models.DecimalField(max_digits=14, decimal_places=3)
    note = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=10, default='Draft')
    version = models.PositiveIntegerField(default=1)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['level', 'scope', 'endpoint', 'metric', 'id']

    @property
    def label(self):
        return metrics.label(self.metric)

    @property
    def unit(self):
        return metrics.unit(self.metric)

    @property
    def symbol(self):
        return metrics.OPERATORS.get(self.operator, self.operator)

    def snapshot(self):
        return {'level': self.level, 'scope': self.scope, 'endpoint': self.endpoint, 'metric': self.metric,
                'operator': self.operator, 'value': f'{Decimal(self.value):.3f}', 'environment': self.environment.name if self.environment_id else '',
                'note': self.note, 'status': self.status}


class PerfTargetHistory(models.Model):
    """Every change of a target (created, edited, approved) with what it looked like then."""
    target = models.ForeignKey(PerfTarget, on_delete=models.CASCADE, related_name='history')
    version = models.PositiveIntegerField()
    action = models.CharField(max_length=20)
    snapshot = models.JSONField(default=dict)
    by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-at', '-id']


class PerfWorkload(models.Model):
    """How real users use the application: how many, doing what in which proportion, how fast, for how long.
    `mix` = [{name, percent, transaction}], percentages add up to 100."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='perf_workloads')
    environment = models.ForeignKey(Environment, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    name = models.CharField(max_length=150)
    description = models.CharField(max_length=500, blank=True)
    model_type = models.CharField(max_length=10, default='concurrent')
    users = models.PositiveIntegerField(null=True, blank=True)              # concurrent-user model
    arrival_rps = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)   # arrival-rate model
    ramp_up_min = models.PositiveIntegerField(default=5)
    steady_min = models.PositiveIntegerField(default=20)
    ramp_down_min = models.PositiveIntegerField(default=5)
    pattern = models.CharField(max_length=10, default='gradual')
    think_min_s = models.DecimalField(max_digits=6, decimal_places=1, default=2)
    think_max_s = models.DecimalField(max_digits=6, decimal_places=1, default=5)
    pacing_s = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True)
    mix = models.JSONField(default=list, blank=True)
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']
        unique_together = ('project', 'name')

    @property
    def total_minutes(self):
        return self.ramp_up_min + self.steady_min + self.ramp_down_min

    @property
    def pattern_name(self):
        return dict(metrics.PATTERNS).get(self.pattern, self.pattern)

    @property
    def json_payload(self):
        """The model as JSON for the edit form (escaped by the template)."""
        import json
        return json.dumps({
            'id': self.pk, 'name': self.name, 'description': self.description, 'environment': self.environment_id,
            'model_type': self.model_type, 'users': self.users, 'arrival_rps': str(self.arrival_rps) if self.arrival_rps is not None else '',
            'pattern': self.pattern, 'ramp_up_min': self.ramp_up_min, 'steady_min': self.steady_min, 'ramp_down_min': self.ramp_down_min,
            'think_min_s': str(self.think_min_s), 'think_max_s': str(self.think_max_s),
            'pacing_s': str(self.pacing_s) if self.pacing_s is not None else '', 'mix': self.mix})

    @property
    def size_label(self):
        if self.model_type == 'arrival':
            return f'{self.arrival_rps} req/s'
        return f'{self.users} users'


class PerfScenario(models.Model):
    """What a performance test exercises: APIs, workflows and database queries that already exist in the project, each
    with its share of the traffic (adds up to 100). `items` = [{kind: case|request|workflow|db, id, percent}]."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='perf_scenarios')
    workload = models.ForeignKey(PerfWorkload, on_delete=models.SET_NULL, null=True, blank=True, related_name='scenarios')
    name = models.CharField(max_length=150)
    description = models.CharField(max_length=500, blank=True)
    items = models.JSONField(default=list)
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']
        unique_together = ('project', 'name')


class PerfSubject(models.Model):
    """Something taken from API Testing (API, saved request, collection, workflow) or Database Testing (query) to be
    performance tested. `data` is a copy of what it was when it was fetched, so the performance team sees the method,
    URL, requests or SQL right here; `ref_id` points back to the source."""
    KINDS = [('case', 'API'), ('request', 'Saved request'), ('collection', 'Collection'), ('workflow', 'Workflow'), ('db', 'Database query')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='perf_subjects')
    kind = models.CharField(max_length=12)
    ref_id = models.PositiveIntegerField()
    name = models.CharField(max_length=600)
    data = models.JSONField(default=dict)
    load = models.JSONField(default=dict, blank=True)   # load settings (threads, ramp-up, loops...): empty = not set
    added_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['kind', 'name', 'id']
        unique_together = ('project', 'kind', 'ref_id')

    @property
    def kind_name(self):
        return dict(self.KINDS).get(self.kind, self.kind)

    @property
    def endpoint(self):
        """The text a target for this subject is filed under."""
        if self.kind in ('case', 'request'):
            return f"{self.data.get('method', '')} {self.data.get('path') or self.data.get('url', '')}".strip()
        return f'{self.kind_name}: {self.name}'

    @property
    def load_summary(self):
        from . import loadcfg
        return loadcfg.summary(self.load)

    @property
    def load_plan(self):
        from . import loadcfg
        return loadcfg.plan(self.load)

    @property
    def load_json(self):
        import json
        return json.dumps(self.load)

    @property
    def is_database(self):
        return self.kind == 'db'

    @property
    def parts(self):
        """The fetched calls of a collection / workflow: [{name, method, url}]."""
        return self.data.get('calls', [])


class PerfPlan(models.Model):
    """A guided test: a URL, a kind of test and the load of each step. It is a plan only: it has not been run."""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='perf_plans')
    name = models.CharField(max_length=150)
    url = models.CharField(max_length=1000)
    method = models.CharField(max_length=7, default='GET')
    kind = models.CharField(max_length=10)
    stages = models.JSONField(default=list)               # [{users, seconds}]
    think_seconds = models.PositiveIntegerField(default=1)   # each virtual user waits this long between two requests
    note = models.CharField(max_length=500, blank=True)
    permission_confirmed = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-id']

    @property
    def kind_name(self):
        from . import quicktest
        return quicktest.KIND_NAMES.get(self.kind, self.kind)

    @property
    def totals(self):
        from . import quicktest
        return quicktest.totals(self.stages)

    @property
    def minutes(self):
        return round(self.totals['seconds'] / 60, 1)

    @property
    def bars(self):
        """[{users, seconds, pct}] for the small bar picture of the steps."""
        peak = self.totals['peak_users'] or 1
        return [{**s, 'pct': max(4, round(100 * s['users'] / peak))} for s in self.stages]

    @property
    def json_payload(self):
        import json
        return json.dumps({'id': self.pk, 'name': self.name, 'url': self.url, 'method': self.method, 'kind': self.kind,
                           'note': self.note, 'think_seconds': self.think_seconds, 'stages': self.stages})


class PerfRun(models.Model):
    """One execution of a guided plan. url / method / stages are copied from the plan so the result always says what
    was really run. `results` = what was measured (see runner.parse); empty until there are samples."""
    STATUSES = ['queued', 'running', 'finished', 'failed', 'stopped']
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='perf_runs')
    plan = models.ForeignKey(PerfPlan, on_delete=models.SET_NULL, null=True, blank=True, related_name='runs')
    plan_name = models.CharField(max_length=150)
    plan_version = models.PositiveIntegerField(default=1)
    kind = models.CharField(max_length=10)
    url = models.CharField(max_length=1000)
    method = models.CharField(max_length=7, default='GET')
    stages = models.JSONField(default=list)
    think_seconds = models.PositiveIntegerField(default=1)
    # Runs started from a fetched API / collection / workflow: the requests that were sent (secrets are not kept in
    # `calls_view`) and the load settings used. Empty for a guided (URL) run.
    calls = models.JSONField(default=list, blank=True)       # [{name, method, url, headers, body, expected}]
    load = models.JSONField(default=dict, blank=True)        # loadcfg settings
    notes = models.JSONField(default=list, blank=True)       # things the tester must know (for example "scripts are not run")
    status = models.CharField(max_length=10, default='queued')
    k6_pid = models.PositiveIntegerField(null=True, blank=True)
    k6_version = models.CharField(max_length=120, blank=True)
    results = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']

    @property
    def planned_seconds(self):
        return sum(int(s['seconds']) for s in self.stages)

    @property
    def peak_users(self):
        return max((int(s['users']) for s in self.stages), default=0)

    @property
    def active(self):
        return self.status in ('queued', 'running')

    @property
    def overall(self):
        return (self.results or {}).get('overall') or {}

    @property
    def kind_name(self):
        from . import quicktest
        if self.kind == 'api':
            return 'API load test'
        return quicktest.KIND_NAMES.get(self.kind, self.kind)

    @property
    def load_summary(self):
        from . import loadcfg
        return loadcfg.summary(self.load)

    @property
    def calls_view(self):
        """The calls without headers and bodies (they can hold tokens)."""
        return [{'name': c['name'], 'method': c['method'], 'url': c['url']} for c in self.calls]
