"""Runs a guided plan with k6 and turns its raw samples into the numbers the Results screen shows.

L1 module: the only place that starts k6. The web server never generates load itself: `start` launches a separate
process (`manage.py run_perf <id>`) which runs k6 and saves the result, so a web restart cannot kill a test.
Anything that was not measured stays None ("Not available"), never 0."""
import json
import math
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings

K6_NOT_FOUND = 'k6 is not installed. Put k6.exe in the project\'s tools/k6 folder or install k6.'


def find_k6():
    """Path of the k6 program or None."""
    candidates = [Path(settings.BASE_DIR) / 'tools' / 'k6' / ('k6.exe' if os.name == 'nt' else 'k6')]
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which('k6')


def k6_version(path=None):
    path = path or find_k6()
    if not path:
        return None
    try:
        out = subprocess.run([path, 'version'], capture_output=True, text=True, timeout=15).stdout.strip()
        return out.split('\n')[0][:120] or None
    except (OSError, subprocess.SubprocessError):
        return None


def run_dir(run_id):
    d = Path(settings.BASE_DIR) / 'tools' / 'runs' / str(run_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def step_schedule(stages):
    """k6 ramping-vus stages: jump to the step's users in 1 s, then hold for the rest of the step."""
    out = []
    for s in stages:
        secs = max(1, int(s['seconds']))
        out.append({'duration': '1s', 'target': int(s['users'])})
        if secs > 1:
            out.append({'duration': f'{secs - 1}s', 'target': int(s['users'])})
    return out


def build_script(url, method, stages, think_seconds):
    """A small k6 script. The URL, method and numbers go in as JSON data, never pasted into code."""
    config = {'url': url, 'method': method, 'think': int(think_seconds), 'stages': step_schedule(stages)}
    return (
        "import http from 'k6/http';\n"
        "import { sleep } from 'k6';\n"
        f"const CFG = {json.dumps(config)};\n"
        "export const options = {\n"
        "  scenarios: { guided: { executor: 'ramping-vus', startVUs: 0, stages: CFG.stages, gracefulRampDown: '0s', gracefulStop: '5s' } },\n"
        "  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],\n"
        "};\n"
        "export default function () {\n"
        "  http.request(CFG.method, CFG.url, null, { timeout: '30s' });\n"
        "  if (CFG.think > 0) sleep(CFG.think);\n"
        "}\n")


def subject_scenario(load, call_count):
    """The k6 scenario that carries out the tester's load settings, and how long each user waits before it starts.
    threads/loops -> that many users each repeating the calls; max users at a time -> only that many are active together
    (the rest wait their turn); ramp-up -> users are started one after the other over that time."""
    threads = int(load['threads'])
    maxc = int(load.get('max_concurrent') or threads)
    loops, duration = load.get('loop_count'), load.get('duration_s')
    vus = min(threads, maxc)
    if loops and maxc < threads:
        scenario = {'executor': 'shared-iterations', 'vus': vus, 'iterations': threads * int(loops),
                    'maxDuration': f'{int(duration)}s' if duration else '1h'}
    elif loops:
        scenario = {'executor': 'per-vu-iterations', 'vus': vus, 'iterations': int(loops),
                    'maxDuration': f'{int(duration)}s' if duration else '1h'}
    else:
        scenario = {'executor': 'constant-vus', 'vus': vus, 'duration': f'{int(duration)}s'}
    if load.get('start_delay_s'):
        scenario['startTime'] = f'{int(load["start_delay_s"])}s'
    scenario['gracefulStop'] = '5s'
    return scenario, (load.get('ramp_up_s', 0) / vus if vus else 0)


def build_subject_script(calls, load):
    """k6 script for a fetched API / collection / workflow. Requests and numbers go in as JSON data, never as code."""
    scenario, stagger = subject_scenario(load, len(calls))
    config = {'calls': calls, 'think': int(load.get('think_time_s', 0)), 'stagger': stagger, 'parallel': int(load.get('simultaneous') or 1)}
    return (
        "import http from 'k6/http';\n"
        "import exec from 'k6/execution';\n"
        "import { sleep } from 'k6';\n"
        f"const CFG = {json.dumps(config)};\n"
        "export const options = {\n"
        f"  scenarios: {{ api: {json.dumps(scenario)} }},\n"
        "  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],\n"
        "};\n"
        "let started = false;\n"
        "function req(c) {\n"
        "  const cb = c.expected ? http.expectedStatuses(c.expected) : http.expectedStatuses({ min: 200, max: 299 });\n"
        "  return [c.method, c.url, c.body, { headers: c.headers, timeout: '30s', tags: { call: c.name }, responseCallback: cb }];\n"
        "}\n"
        "export default function () {\n"
        "  if (!started) { started = true; if (CFG.stagger > 0) sleep((exec.vu.idInTest - 1) * CFG.stagger); }\n"
        "  for (const c of CFG.calls) {\n"
        "    if (CFG.parallel > 1) http.batch(Array.from({ length: CFG.parallel }, () => req(c)));\n"
        "    else { const r = req(c); http.request(r[0], r[1], r[2], r[3]); }\n"
        "    if (CFG.think > 0) sleep(CFG.think);\n"
        "  }\n"
        "}\n")


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    k = (len(sorted_values) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def _round(x, n=1):
    return None if x is None else round(x, n)


def _stats(durations, errors, seconds):
    """The measured numbers of a set of requests. None where nothing was measured."""
    n = len(durations)
    if n == 0:
        return {'samples': 0, 'avg_ms': None, 'min_ms': None, 'max_ms': None, 'p90_ms': None, 'p95_ms': None, 'p99_ms': None,
                'error_rate_pct': None, 'throughput_rps': None, 'errors': 0}
    d = sorted(durations)
    return {'samples': n, 'avg_ms': _round(sum(d) / n), 'min_ms': _round(d[0]), 'max_ms': _round(d[-1]),
            'p90_ms': _round(percentile(d, 90)), 'p95_ms': _round(percentile(d, 95)), 'p99_ms': _round(percentile(d, 99)),
            'error_rate_pct': _round(100 * errors / n, 2), 'throughput_rps': _round(n / seconds, 2) if seconds else None, 'errors': errors}


def _ts(text):
    return datetime.fromisoformat(text.replace('Z', '+00:00')).astimezone(timezone.utc).timestamp()


def parse(path, stages, bucket=5):
    """Read k6's JSON-lines output (also while it is still being written) and return
    {overall, steps, timeline, statuses, seconds, t0}. Lines that are cut off are skipped."""
    reqs, vus = [], []                         # reqs: (t, ms, failed, status)
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if '"Point"' not in line:
                    continue
                try:
                    row = json.loads(line)
                    metric, data = row['metric'], row['data']
                    if metric == 'http_req_duration':
                        tags = data.get('tags') or {}
                        status = int(tags.get('status') or 0)
                        failed = tags.get('expected_response') == 'false' or status == 0
                        reqs.append((_ts(data['time']), float(data['value']), failed, status, tags.get('call') or ''))
                    elif metric == 'vus':
                        vus.append((_ts(data['time']), float(data['value'])))
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    if not reqs:
        return {'overall': _stats([], 0, 0), 'steps': [], 'timeline': [], 'statuses': {}, 'seconds': 0, 't0': None}
    t0 = min(min(r[0] for r in reqs), min((v[0] for v in vus), default=reqs[0][0]))
    tmax = max(r[0] for r in reqs)
    seconds = max(1.0, tmax - t0)
    overall = _stats([r[1] for r in reqs], sum(1 for r in reqs if r[2]), seconds)
    statuses = {}
    for r in reqs:
        statuses[str(r[3])] = statuses.get(str(r[3]), 0) + 1
    steps, start = [], 0
    for i, s in enumerate(stages, start=1):
        end = start + int(s['seconds'])
        part = [r for r in reqs if start <= r[0] - t0 < end]
        st = _stats([r[1] for r in part], sum(1 for r in part if r[2]), int(s['seconds']))
        st.update({'step': i, 'users': int(s['users']), 'seconds': int(s['seconds'])})
        steps.append(st)
        start = end
    timeline = []
    for b in range(int(seconds // bucket) + 1):
        lo, hi = b * bucket, (b + 1) * bucket
        part = [r for r in reqs if lo <= r[0] - t0 < hi]
        users = [v[1] for v in vus if lo <= v[0] - t0 < hi]
        if not part and not users:
            continue
        d = sorted(r[1] for r in part)
        timeline.append({'t': lo, 'avg_ms': _round(sum(d) / len(d)) if d else None, 'p95_ms': _round(percentile(d, 95)),
                         'requests': len(part), 'errors': sum(1 for r in part if r[2]), 'users': round(max(users)) if users else None})
    out = {'overall': overall, 'steps': steps, 'timeline': timeline, 'statuses': statuses, 'seconds': round(seconds, 1), 't0': t0}
    names = list(dict.fromkeys(r[4] for r in reqs if r[4]))          # per API: only when the script tagged its calls
    if names:
        out['calls'] = [dict(_stats([r[1] for r in reqs if r[4] == n], sum(1 for r in reqs if r[4] == n and r[2]), seconds), name=n) for n in names]
    return out


# ------------------------------------------------------------------ process control
def start(run):
    """Launch `manage.py run_perf <id>` as its own process. Returns (ok, message)."""
    if not find_k6():
        return False, K6_NOT_FOUND
    flags = 0
    if os.name == 'nt':
        flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0) | getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    log = open(run_dir(run.pk) / 'runner.log', 'ab')
    subprocess.Popen([sys.executable, str(Path(settings.BASE_DIR) / 'manage.py'), 'run_perf', str(run.pk)],
                     stdout=log, stderr=log, stdin=subprocess.DEVNULL, cwd=str(settings.BASE_DIR), creationflags=flags, close_fds=True)
    return True, ''


def is_alive(pid):
    if not pid:
        return False
    try:
        if os.name == 'nt':
            out = subprocess.run(['tasklist', '/FI', f'PID eq {int(pid)}', '/NH'], capture_output=True, text=True, timeout=15).stdout
            return str(int(pid)) in out
        os.kill(int(pid), 0)
        return True
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def kill(pid):
    """Stop k6 (and anything it started)."""
    if not pid:
        return
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(int(pid)), '/T', '/F'], capture_output=True, timeout=20)
        else:
            os.kill(int(pid), 15)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
