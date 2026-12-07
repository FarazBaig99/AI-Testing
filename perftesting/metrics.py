"""What a performance target can be about. One place, so the form, the validation, the dashboard and (later) the
result evaluation all agree on names, units and direction.

key -> (label, unit, direction, max)  direction: 'le' = measured value must be at most the target (latency, errors,
CPU...), 'ge' = at least the target (throughput, availability, users)."""
METRICS = {
    'avg_ms': ('Average response time', 'ms', 'le', None),
    'p90_ms': ('P90 response time', 'ms', 'le', None),
    'p95_ms': ('P95 response time', 'ms', 'le', None),
    'p99_ms': ('P99 response time', 'ms', 'le', None),
    'error_rate_pct': ('Error rate', '%', 'le', 100),
    'throughput_rps': ('Throughput', 'req/s', 'ge', None),
    'concurrent_users': ('Concurrent users handled', 'users', 'ge', None),
    'cpu_pct': ('CPU utilization', '%', 'le', 100),
    'memory_pct': ('Memory utilization', '%', 'le', 100),
    'db_ms': ('Database response time', 'ms', 'le', None),
    'availability_pct': ('Availability', '%', 'ge', 100),
    'recovery_min': ('Recovery time after failure', 'min', 'le', None),
}
LEVELS = ['SLA', 'SLO']                       # SLA: agreed with the business. SLO: the team's own, stricter objective.
SCOPES = ['Project', 'API', 'Endpoint']
OPERATORS = {'le': '≤', 'ge': '≥'}
PATTERNS = [('constant', 'Constant'), ('gradual', 'Gradual ramp'), ('step', 'Step increase'), ('spike', 'Spike')]
MODEL_TYPES = [('concurrent', 'Concurrent users'), ('arrival', 'Arrival rate (requests per second)')]


def label(metric):
    return METRICS[metric][0] if metric in METRICS else metric


def unit(metric):
    return METRICS[metric][1] if metric in METRICS else ''


def direction(metric):
    return METRICS[metric][2] if metric in METRICS else 'le'


def evaluate(metric, measured, target_value):
    """True / False when the measured value meets the target, None when nothing was measured (Not evaluated)."""
    if measured is None:
        return None
    return measured <= target_value if direction(metric) == 'le' else measured >= target_value
