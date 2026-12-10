"""Runs a collection: functional (each request once per iteration, pass/fail on the status code) or performance
(virtual users for a duration / number of iterations). Runs execute in a background thread inside the server;
the in-process scheduler starts runs that are due."""
import csv
import io
import json
import logging
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.db import close_old_connections, connection
from django.utils import timezone

from . import lov, auth, learn, rmq, runner, scripting
from .models import ApiGlobals, CollectionRequest, CollectionRun, RunResult, RunSchedule

log = logging.getLogger(__name__)

MAX_ITERATIONS = 100
MAX_DATA_ROWS = 500         # rows of a data-driven run (one iteration per row)
MAX_DELAY_MS = 60000
MAX_RETRIES = 5
MAX_VUS = 100
MAX_DURATION = 1800
MAX_VU_ITERATIONS = 10000
BODY_LIMIT = 20000          # response body kept per functional result
SAMPLE_CAP = 50000          # response times kept per API for percentiles (reservoir sampling)
SPEC_FIELDS = ['method', 'url', 'params', 'headers', 'auth', 'body_mode', 'raw_language', 'body', 'form_data',
               'urlencoded', 'graphql_query', 'graphql_variables', 'verify_ssl', 'pre_request_script', 'test_script']


# ---------- pass rule ----------

def expected_status(item):
    """The status code a request must return; None means any 2xx."""
    if item.expected_status:
        return item.expected_status
    if item.source_id and item.source:
        return item.source.expected_status
    return None


def expected_label(item):
    code = expected_status(item)
    return str(code) if code else '2xx'


def is_pass(result, expected):
    if not result.get('ok'):
        return False
    return result['status'] == expected if expected else 200 <= result['status'] < 300


def _request_snapshot(req):
    """What was actually sent, for the run detail. Body is capped and the auth secret is left out."""
    auth = req.get('auth') or {}
    safe_auth = {k: auth.get(k) for k in ('type', 'username', 'key', 'add_to', 'profile') if auth.get(k)}
    body = req.get('body') or ''
    return {'method': req.get('method', ''), 'url': req.get('url', ''),
            'headers': req.get('headers') or [], 'params': req.get('params') or [],
            'body_mode': req.get('body_mode', ''), 'body': body[:BODY_LIMIT], 'auth': safe_auth}


def _spec(item):
    return {f: getattr(item, f) for f in SPEC_FIELDS}


def _ordered_items(collection, ids):
    """Requests of the collection that are in `ids`, in the collection's order."""
    wanted = {int(i) for i in ids}
    return [r for r in collection.ordered_requests() if r.pk in wanted]


def _stop_requested(run):
    return CollectionRun.objects.filter(pk=run.pk, stop_requested=True).exists()


# ---------- data-driven runs ----------

def parse_data_rows(text):
    """Rows for a data-driven run: a JSON array of objects, or CSV with a header line.
    Returns (rows, error); each row is a {column: value} dict of strings/values."""
    text = (text or '').strip().lstrip('﻿')
    if not text:
        return [], ''
    rows = []
    if text[0] in '[{':
        try:
            data = json.loads(text)
        except ValueError as e:
            return [], f'The data is not valid JSON: {e}'
        data = [data] if isinstance(data, dict) else data
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            return [], 'JSON data must be an array of objects, e.g. [{"id": 1}, {"id": 2}].'
        rows = [{str(k): v for k, v in r.items()} for r in data]
    else:
        try:
            dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=',;\t|') if ',' not in text.splitlines()[0] else csv.excel
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        if not reader.fieldnames or any(not (f or '').strip() for f in reader.fieldnames):
            return [], 'The first CSV line must be the column names (they become the {{variables}}).'
        for r in reader:
            rows.append({(k or '').strip(): ('' if v is None else v) for k, v in r.items() if k is not None})
    if not rows:
        return [], 'The data has no rows.'
    if len(rows) > MAX_DATA_ROWS:
        return [], f'At most {MAX_DATA_ROWS} data rows are allowed; this has {len(rows)}.'
    return rows, ''


# ---------- functional ----------

class RunVariables:
    """Variables shared by the requests of one run: one environment scope per environment, plus the
    collection variables and globals. Kept in the database at the end when the run asks for it."""

    def __init__(self, collection):
        self.collection = collection
        self.globals_obj = ApiGlobals.load()
        self.shared = scripting.Scopes(collection=scripting.rows_to_dict(collection.variables),
                                       globals_=scripting.rows_to_dict(self.globals_obj.variables))
        self.envs = {}          # env id -> (env, Scopes holding that environment's values)
        self.projects = {}
        self.lovs = {}      # project id -> (project, {project variables}); shared by its environments

    def scopes_for(self, env):
        """A Scopes object for one request; environment values are kept per environment, project values per project."""
        scopes = scripting.Scopes(collection=self.shared.collection, globals_=self.shared.globals,
                                  local=self.shared.local)
        if env is not None:
            if env.pk not in self.envs:
                self.envs[env.pk] = (env, scripting.Scopes(scripting.rows_to_dict(env.variables), env=env))
            if env.project_id not in self.projects:
                self.projects[env.project_id] = (env.project, scripting.rows_to_dict(scripting.project_rows(env)))
            held = self.envs[env.pk][1]
            scopes.environment, scopes.injected, scopes.injected_values = held.environment, held.injected, held.injected_values
            scopes.project = self.projects[env.project_id][1]
        scopes.lovs = self.lovs_for(env.project if env is not None else None)
        return scopes

    def lovs_for(self, project):
        key = project.pk if project is not None else None
        if key not in self.lovs:
            self.lovs[key] = lov.Registry.load(project)
        return self.lovs[key]

    def keep(self, scopes, env):
        self.shared.collection, self.shared.globals, self.shared.local = scopes.collection, scopes.globals, scopes.local
        if env is not None:
            self.envs[env.pk][1].environment = scopes.environment
            self.projects[env.project_id] = (self.projects[env.project_id][0], scopes.project)

    def save(self):
        for env, held in self.envs.values():
            scripting.save_scopes(held, env=env, save_globals=False, save_project=False)
        for project, values in self.projects.values():
            scripting.save_project_scope(values, project)
        scripting.save_scopes(self.shared, collection=self.collection)


def run_functional(run, sender=None):
    send = sender or auth.sender()                     # one cookie jar per login + automatic Keycloak re-login
    cfg = run.config
    items = _ordered_items(run.collection, cfg.get('items', []))
    data = cfg.get('data') or []
    iterations = len(data) if data else cfg.get('iterations', 1)     # data-driven: one iteration per row
    summary = {'planned': len(items) * iterations, 'done': 0, 'passed': 0, 'failed': 0, 'total_ms': 0,
               'iterations': iterations, 'current_iteration': 0, 'tests_total': 0, 'tests_passed': 0}
    variables = RunVariables(run.collection)
    stopped = False
    with scripting.ScriptEngine() as engine:
        stopped = _functional_loop(run, items, iterations, cfg, summary, variables, engine, send)
    if cfg.get('keep_variables', True):
        variables.save()
    run.summary = summary
    if stopped and _stop_requested(run):
        return 'stopped'
    return 'passed' if summary['failed'] == 0 and summary['done'] else 'failed'


def _functional_loop(run, items, iterations, cfg, summary, variables, engine, send):
    data = cfg.get('data') or []
    data_keys = set()
    for iteration in range(1, iterations + 1):
        summary['current_iteration'] = iteration
        if data:       # this row's columns become local variables ({{column}}) for the whole iteration
            for k in data_keys:
                variables.shared.local.pop(k, None)
            row = data[iteration - 1]
            data_keys = set(row)
            variables.shared.local.update(row)
        for position, item in enumerate(items, 1):
            if _stop_requested(run):
                return True
            expected = expected_status(item)
            scopes = variables.scopes_for(item.environment)
            for attempt in range(1 + cfg.get('retries', 0)):       # a failed request is re-sent up to `retries` times
                out = scripting.execute(_spec(item), item.environment, scopes, engine, run.collection,
                                        send=lambda s, e, files=None: send(s, e),
                                        info={'requestName': item.name, 'requestId': str(item.pk),
                                              'iteration': iteration - 1, 'iterationCount': iterations})
                if is_pass(out['result'], expected) and not [t for t in out['tests'] if not t.get('passed')]                         and not out['errors']:
                    break
                if attempt < cfg.get('retries', 0) and cfg.get('retry_delay_ms'):
                    time.sleep(cfg['retry_delay_ms'] / 1000)
            out.setdefault('retried', attempt)
            variables.keep(scopes, item.environment)
            result, tests, errors = out['result'], out['tests'], out['errors']
            learn.observe(out.get('request') or _spec(item), result)   # the brain learns from every run, not just a manual send
            failed_tests = [t for t in tests if not t.get('passed')]
            passed = is_pass(result, expected) and not failed_tests and not errors
            body = result.get('body') or ''
            problems = [result.get('error', '')] + [f"{e['script']}: {e['message']}" for e in errors]
            run_result = RunResult.objects.create(
                run=run, request=item, iteration=iteration, position=position, name=item.name, method=item.method,
                url=result.get('url') or out['request'].get('url') or item.url, expected=expected_label(item),
                status_code=result.get('status'), ms=result.get('ms'), size=result.get('size'), passed=passed,
                error='\n'.join(p for p in problems if p), response_headers=result.get('headers', []),
                response_body=body[:BODY_LIMIT] + ('\n... (cut)' if len(body) > BODY_LIMIT else ''),
                request_snapshot=_request_snapshot(out.get('request') or {}),
                tests=tests, console=out['console'])
            rmq.save_watch(result.get('rmq'), run_result=run_result)
            summary['tests_total'] += len(tests)
            summary['tests_passed'] += len(tests) - len(failed_tests)
            summary['done'] += 1
            summary['passed' if passed else 'failed'] += 1
            summary['total_ms'] += result.get('ms') or 0
            summary['avg_ms'] = round(summary['total_ms'] / summary['done'])
            run.summary = summary
            run.save(update_fields=['summary'])
            if not passed and cfg.get('stop_on_fail'):
                summary['stopped_on'] = item.name
                return True
            if cfg.get('delay_ms'):
                time.sleep(cfg['delay_ms'] / 1000)
    return False


# ---------- performance ----------

def _percentile(sorted_values, pct):
    if not sorted_values:
        return None
    k = (len(sorted_values) - 1) * pct / 100
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    return round(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo))


class Stats:
    """Thread-safe counters for a performance run."""

    def __init__(self, items):
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.per = {i.pk: {'name': i.name, 'method': i.method, 'count': 0, 'errors': 0, 'sum': 0,
                           'min': None, 'max': None, 'samples': [], 'codes': {}} for i in items}
        self.buckets = {}       # second -> [count, errors, sum_ms]
        self.active_vus = 0

    def record(self, item_id, ms, ok, code):
        second = int(time.monotonic() - self.started)
        with self.lock:
            p = self.per[item_id]
            p['count'] += 1
            p['errors'] += 0 if ok else 1
            p['sum'] += ms
            p['min'] = ms if p['min'] is None else min(p['min'], ms)
            p['max'] = ms if p['max'] is None else max(p['max'], ms)
            if len(p['samples']) < SAMPLE_CAP:
                p['samples'].append(ms)
            else:
                j = random.randrange(p['count'])
                if j < SAMPLE_CAP:
                    p['samples'][j] = ms
            key = str(code or 'error')
            p['codes'][key] = p['codes'].get(key, 0) + 1
            b = self.buckets.setdefault(second, [0, 0, 0])
            b[0] += 1
            b[1] += 0 if ok else 1
            b[2] += ms

    @staticmethod
    def _metrics(count, errors, total, samples, lo, hi, elapsed):
        s = sorted(samples)
        return {'requests': count, 'errors': errors, 'error_pct': round(errors * 100 / count, 2) if count else 0,
                'rps': round(count / elapsed, 2) if elapsed else 0, 'avg': round(total / count) if count else None,
                'min': lo, 'max': hi, 'p50': _percentile(s, 50), 'p90': _percentile(s, 90),
                'p95': _percentile(s, 95), 'p99': _percentile(s, 99)}

    def snapshot(self):
        with self.lock:
            elapsed = max(time.monotonic() - self.started, 0.001)
            apis, all_samples, codes = [], [], {}
            count = errors = total = 0
            lo = hi = None
            for item_id, p in self.per.items():
                apis.append(dict(self._metrics(p['count'], p['errors'], p['sum'], p['samples'], p['min'], p['max'],
                                               elapsed), id=item_id, name=p['name'], method=p['method'],
                                 codes=dict(p['codes'])))
                count, errors, total = count + p['count'], errors + p['errors'], total + p['sum']
                all_samples += p['samples']
                if p['min'] is not None:
                    lo = p['min'] if lo is None else min(lo, p['min'])
                    hi = p['max'] if hi is None else max(hi, p['max'])
                for k, v in p['codes'].items():
                    codes[k] = codes.get(k, 0) + v
            last = max(self.buckets) if self.buckets else -1
            series = [{'t': s, 'count': self.buckets.get(s, [0, 0, 0])[0], 'errors': self.buckets.get(s, [0, 0, 0])[1],
                       'avg': round(self.buckets[s][2] / self.buckets[s][0]) if s in self.buckets else None}
                      for s in range(last + 1)]
            return {'totals': self._metrics(count, errors, total, all_samples, lo, hi, elapsed), 'apis': apis,
                    'series': series, 'codes': codes, 'elapsed': round(elapsed, 1), 'active_vus': self.active_vus,
                    'degradation': _degradation(series)}


def _degradation(series):
    """Performance degradation: average response time of the first third of the run against the last third."""
    pts = [x for x in series if x['avg'] is not None]
    if len(pts) < 6:
        return None
    n = len(pts) // 3
    first = sum(x['avg'] * x['count'] for x in pts[:n]) / max(1, sum(x['count'] for x in pts[:n]))
    last = sum(x['avg'] * x['count'] for x in pts[-n:]) / max(1, sum(x['count'] for x in pts[-n:]))
    pct = round((last - first) * 100 / first, 1) if first else None
    return {'first_avg': round(first), 'last_avg': round(last), 'change_pct': pct,
            'degraded': bool(pct is not None and pct > 25)}


def _steps(items, modes):
    """Group consecutive 'parallel' requests so they are fired together; others go one by one."""
    steps = []
    for item in items:
        parallel = modes.get(str(item.pk)) == 'parallel'
        if parallel and steps and steps[-1][0]:
            steps[-1][1].append(item)
        else:
            steps.append((parallel, [item]))
    return [group for _, group in steps]


def run_performance(run, sender=None, tick=1.0):
    cfg = run.config
    items = _ordered_items(run.collection, [e['id'] for e in cfg.get('items', [])])
    send = sender or _performance_sender(items)
    modes = {str(e['id']): e.get('mode', 'sequence') for e in cfg.get('items', [])}
    vus, ramp_up = cfg.get('vus', 1), cfg.get('ramp_up', 0)
    by_duration = cfg.get('stop_by', 'duration') == 'duration'
    duration, vu_iterations = cfg.get('duration', 60), cfg.get('iterations', 1)
    variables = RunVariables(run.collection)
    prepared = {}
    for i in items:
        scopes = variables.scopes_for(i.environment)
        spec = {k: v for k, v in _spec(i).items() if k not in ('pre_request_script', 'test_script')}
        prepared[i.pk] = (scopes.substitute(spec), i.environment, expected_status(i))
    steps = _steps(items, modes)
    stats = Stats(items)
    stop = threading.Event()
    deadline = stats.started + duration if by_duration else None

    def fire(item):
        spec, env, expected = prepared[item.pk]
        result = send(spec, env)
        stats.record(item.pk, result.get('ms') or 0, is_pass(result, expected), result.get('status'))

    profile = cfg.get('profile', 'load') if by_duration else 'load'
    base_vus = max(1, vus // 5)

    def virtual_user(index):
        if profile == 'spike' and index >= base_vus:
            # spike: a fifth of the users run steadily; the rest join suddenly for the middle of the run
            if stop.wait(duration * 0.4):
                return
            spike_end = stats.started + duration * 0.6
        else:
            spike_end = None
            if profile == 'stress':
                ramp = duration * 0.8          # stress: users keep arriving until almost the end
                if stop.wait(ramp * index / vus):
                    return
            elif ramp_up and stop.wait(ramp_up * index / vus):
                return
        with stats.lock:
            stats.active_vus += 1
        pool = ThreadPoolExecutor(max_workers=max(len(g) for g in steps)) if any(len(g) > 1 for g in steps) else None
        try:
            done = 0
            while not stop.is_set():
                if deadline and time.monotonic() >= deadline:
                    break
                if spike_end and time.monotonic() >= spike_end:
                    break
                if not deadline and done >= vu_iterations:
                    break
                for group in steps:
                    if stop.is_set() or (deadline and time.monotonic() >= deadline):
                        break
                    if len(group) == 1:
                        fire(group[0])
                    else:
                        list(pool.map(fire, group))
                done += 1
        finally:
            if pool:
                pool.shutdown(wait=True)
            with stats.lock:
                stats.active_vus -= 1

    threads = [threading.Thread(target=virtual_user, args=(i,), daemon=True) for i in range(vus)]
    for t in threads:
        t.start()
    stopped = False
    while any(t.is_alive() for t in threads):
        time.sleep(tick)
        if _stop_requested(run):
            stopped = True
            stop.set()
        if deadline and time.monotonic() > deadline + runner.TIMEOUT + 5:
            stop.set()          # a hung request must not keep the run open
        run.summary = dict(stats.snapshot(), config_vus=vus)
        run.save(update_fields=['summary'])
    for t in threads:
        t.join()
    summary = dict(stats.snapshot(), config_vus=vus)
    totals = summary['totals']
    reasons = []
    if totals['requests'] == 0:
        reasons.append('No request was sent.')
    if totals['error_pct'] > cfg.get('max_error_pct', 1):
        reasons.append(f"Error rate {totals['error_pct']}% is above {cfg.get('max_error_pct', 1)}%.")
    if cfg.get('max_p95') and (totals['p95'] or 0) > cfg['max_p95']:
        reasons.append(f"p95 {totals['p95']} ms is above {cfg['max_p95']} ms.")
    summary['fail_reasons'] = reasons
    run.summary = summary
    if stopped:
        return 'stopped'
    return 'failed' if reasons else 'passed'


def _performance_sender(items):
    """One cookie jar per login; every login the items use logs in once before the load starts."""
    jars, keys = {}, {}
    for item in items:
        choice = auth.choice_of({'auth': item.auth})
        profile = auth.profile_for(item.environment, choice)
        key = profile.pk if profile else None
        keys[(item.environment_id, choice)] = key
        if key not in jars:
            jars[key] = auth.load_jar(profile)
            if profile:
                auth.login(profile, jars[key], save=False)
                auth.save_jar(jars[key], profile)

    def send(spec, env, files=None):
        key = keys.get((env.pk if env else None, auth.choice_of(spec)))
        # load runs send many requests per second: RMQ watching (one broker round-trip per call) is for
        # functional runs and single sends, not here.
        return runner.send(spec, env, jar=jars.setdefault(key, auth.load_jar()), rmq=False)
    return send


# ---------- execution ----------

def execute(run, sender=None, smtp=None):
    """Run synchronously (the background thread calls this). Returns the run."""
    from .mail import send_run_report
    run.status, run.started_at = 'running', timezone.now()
    run.save(update_fields=['status', 'started_at'])
    try:
        if run.kind == 'performance':
            run.status = run_performance(run, sender)
        else:
            run.status = run_functional(run, sender)
    except Exception as exc:       # the run must always end with a status
        log.exception('Collection run %s failed', run.pk)
        run.status, run.error = 'error', f'{type(exc).__name__}: {exc}'
    run.finished_at = timezone.now()
    run.save(update_fields=['status', 'error', 'summary', 'finished_at'])
    send_run_report(run, smtp=smtp)
    return run


def _background(run_id):
    close_old_connections()
    try:
        execute(CollectionRun.objects.select_related('collection').get(pk=run_id))
    finally:
        connection.close()


def worker_mode():
    """True when runs are executed by a separate `manage.py run_worker` process instead of web-server threads."""
    return os.environ.get('RUN_EXECUTION', 'thread').lower() == 'worker'


def start_run(run):
    if worker_mode():
        return              # the run stays 'queued'; a run_worker process claims it
    threading.Thread(target=_background, args=(run.pk,), daemon=True, name=f'collection-run-{run.pk}').start()


def claim_next():
    """Atomically take the oldest queued run (safe with several workers). Returns the run or None."""
    for pk in CollectionRun.objects.filter(status='queued').order_by('created_at').values_list('pk', flat=True)[:10]:
        if CollectionRun.objects.filter(pk=pk, status='queued').update(status='running', started_at=timezone.now()):
            return CollectionRun.objects.select_related('collection').get(pk=pk)
    return None


def worker_loop(poll=2.0, once=False, stop=None):
    """Execute queued runs and fire due schedules. This is what `manage.py run_worker` runs."""
    os.environ['RUN_EXECUTION'] = 'worker'
    # runs a crashed worker left half-done can never finish (queued ones are still fine)
    CollectionRun.objects.filter(status='running').update(
        status='error', error='The worker stopped during this run.', finished_at=timezone.now())
    last_tick = 0.0
    while not (stop and stop.is_set()):
        close_old_connections()
        try:
            if time.monotonic() - last_tick >= 30:
                last_tick = time.monotonic()
                tick()
            run = claim_next()
            if run:
                execute(run)
                continue                 # look for more work straight away
        except Exception:
            log.exception('Worker loop failed')
        finally:
            connection.close()
        if once:
            return
        time.sleep(poll)


# ---------- scheduler ----------

_scheduler_started = False


def tick(now=None, start=start_run):
    """Start every enabled schedule that is due. Returns the runs started."""
    from .schedules import next_run
    now = now or timezone.now()
    started = []
    for schedule in RunSchedule.objects.filter(enabled=True, next_run_at__lte=now).select_related('collection'):
        schedule.last_run_at = now
        schedule.next_run_at = next_run(schedule, now)
        schedule.save(update_fields=['last_run_at', 'next_run_at'])
        if schedule.runs.filter(status__in=('queued', 'running')).exists():
            continue        # the previous run of this schedule is still going
        run = CollectionRun.objects.create(collection=schedule.collection, schedule=schedule, kind=schedule.kind,
                                           trigger='schedule', config=schedule.config, emails=schedule.emails,
                                           email_when=schedule.email_when, created_by=schedule.created_by)
        start(run)
        started.append(run)
    return started


def _scheduler_loop():
    time.sleep(3)
    close_old_connections()
    # runs that were going when the server stopped can never finish
    CollectionRun.objects.filter(status__in=('queued', 'running')).update(
        status='error', error='The server stopped during this run.', finished_at=timezone.now())
    while True:
        try:
            close_old_connections()
            tick()
        except Exception:
            log.exception('Collection scheduler tick failed')
        finally:
            connection.close()
        time.sleep(30)


def start_scheduler():
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True
    threading.Thread(target=_scheduler_loop, daemon=True, name='collection-scheduler').start()
