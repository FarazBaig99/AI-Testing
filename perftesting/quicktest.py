"""Guided performance test for people who do not know APIs: a URL, a type of test and the load of each step.
The step table is worked out from the numbers the user gives (maximum users, number of steps, seconds per step); the
user can then change every step. Nothing is run here: this only prepares the plan."""
from urllib.parse import urlsplit

KINDS = [
    ('smoke', 'Smoke test', 'bi-wind', 'One user, a short time. Checks that the page works before any real load.',
     'Use first, to be sure the URL answers.'),
    ('load', 'Load test', 'bi-people', 'Users go up step by step to the number you expect on a normal busy day and stay there.',
     'Shows how the system behaves with the traffic you expect.'),
    ('stress', 'Stress test', 'bi-lightning-charge', 'Users keep increasing step by step past the normal level, up to your maximum, then drop to see recovery.',
     'Shows where the system starts to slow down or fail (its breaking point).'),
    ('spike', 'Spike test', 'bi-graph-up-arrow', 'Normal users, then a sudden jump to your maximum, then back to normal.',
     'Shows how the system handles a sudden rush (a sale, a deadline).'),
    ('soak', 'Soak test', 'bi-hourglass-split', 'A steady number of users for a long time.',
     'Shows problems that appear only after hours (memory leaks, slow-downs).'),
]
KIND_NAMES = {k: name for k, name, *_ in KINDS}
METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']
MAX_USERS = 100_000
MAX_STEPS = 50
MAX_SECONDS = 24 * 3600


def _users(x):
    return max(1, int(round(x)))


def generate(kind, max_users, steps, seconds, normal_users=None):
    """[{users, seconds, label}] for the chosen kind of test. Raises ValueError with a plain message."""
    if kind not in KIND_NAMES:
        raise ValueError('Choose a type of test.')
    if kind == 'smoke':
        return [{'users': 1, 'seconds': seconds or 60, 'label': 'One user checks that it works'}]
    if not 1 <= max_users <= MAX_USERS:
        raise ValueError(f'Maximum users must be between 1 and {MAX_USERS}.')
    if not 1 <= steps <= MAX_STEPS:
        raise ValueError(f'Number of steps must be between 1 and {MAX_STEPS}.')
    if not 1 <= seconds <= MAX_SECONDS:
        raise ValueError('Seconds per step must be at least 1.')
    if kind == 'load':
        out = [{'users': _users(max_users * i / steps), 'seconds': seconds, 'label': 'Ramping up'} for i in range(1, steps)]
        out.append({'users': max_users, 'seconds': seconds, 'label': 'Holding the expected load'})
        return out
    if kind == 'stress':
        out = [{'users': _users(max_users * i / steps), 'seconds': seconds, 'label': 'Increasing the load'} for i in range(1, steps + 1)]
        out[-1]['label'] = 'Maximum load'
        out.append({'users': out[0]['users'], 'seconds': seconds, 'label': 'Back to the lowest load: does it recover?'})
        return out
    if kind == 'spike':
        if not normal_users or not 1 <= normal_users < max_users:
            raise ValueError('Normal users must be at least 1 and less than the maximum.')
        return [{'users': normal_users, 'seconds': seconds, 'label': 'Normal traffic'},
                {'users': max_users, 'seconds': seconds, 'label': 'Sudden spike'},
                {'users': normal_users, 'seconds': seconds, 'label': 'Back to normal: does it recover?'}]
    return [{'users': max_users, 'seconds': seconds * steps, 'label': 'Steady load for a long time'}]       # soak


def clean_think(raw):
    """(seconds, error): the wait of a virtual user between two requests. Empty means 1."""
    raw = (raw if raw is not None else '').strip()
    if not raw:
        return 1, ''
    try:
        value = float(raw)
    except ValueError:
        return None, 'The wait between requests must be a number of seconds.'
    if value != int(value) or not 0 <= value <= 3600:
        return None, 'The wait between requests must be a whole number of seconds from 0 to 3600.'
    return int(value), ''


def clean_url(raw):
    """(url, error). Only http(s) URLs, no password inside the address."""
    url = (raw or '').strip()
    if not url:
        return None, 'Enter the URL of the page or service to test.'
    if len(url) > 1000:
        return None, 'The URL is too long.'
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return None, 'The URL must start with http:// or https:// and have a host name.'
    if parts.username or parts.password:
        return None, 'Do not put a user name or password inside the URL.'
    return url, ''


def clean_stages(users, seconds):
    """(stages, error) from the step table the user confirmed."""
    stages = []
    for i, (u, s) in enumerate(zip(users, seconds), start=1):
        if not str(u).strip() and not str(s).strip():
            continue
        try:
            u, s = float(u), float(s)
        except ValueError:
            return None, f'Step {i}: users and seconds must be numbers.'
        if u != int(u) or s != int(s):
            return None, f'Step {i}: use whole numbers.'
        if not 1 <= u <= MAX_USERS:
            return None, f'Step {i}: users must be between 1 and {MAX_USERS}.'
        if not 1 <= s <= MAX_SECONDS:
            return None, f'Step {i}: seconds must be at least 1.'
        stages.append({'users': int(u), 'seconds': int(s)})
    if not stages:
        return None, 'There are no steps. Choose the test type and build the steps first.'
    if len(stages) > MAX_STEPS + 1:
        return None, f'Too many steps (most {MAX_STEPS + 1}).'
    return stages, ''


def totals(stages):
    return {'peak_users': max((s['users'] for s in stages), default=0), 'seconds': sum(s['seconds'] for s in stages), 'steps': len(stages)}
