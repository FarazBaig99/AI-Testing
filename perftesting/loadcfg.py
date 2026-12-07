"""Load settings of one thing under test (JMeter-style thread group). Every number is the tester's input: nothing is
assumed, an empty settings box means "not set"."""

FIELDS = [
    # key, label, minimum, hint
    ('threads', 'Number of threads (users)', 1, 'How many virtual users run the test.'),
    ('ramp_up_s', 'Ramp-up period (seconds)', 0, 'Time over which all users are started. 0 = all start at once.'),
    ('loop_count', 'Loop count', 1, 'How many times each user repeats the test. Leave empty to run for the duration instead.'),
    ('duration_s', 'Duration (seconds)', 1, 'Run for this long (needed when the loop count is empty).'),
    ('max_concurrent', 'Max users at a time', 1, 'At most this many users are active together (for example 5 users logged in at the same time).'),
    ('simultaneous', 'Simultaneous hits', 1, 'Every call is sent this many times at exactly the same moment (for example 2 hits together).'),
    ('think_time_s', 'Think time (seconds)', 0, 'Pause of a user between two requests.'),
    ('start_delay_s', 'Start delay (seconds)', 0, 'Wait before the test starts.'),
]
LABELS = {k: label for k, label, _, _ in FIELDS}
MAX = 1_000_000


def _int(raw, label, minimum):
    raw = (raw or '').strip()
    if not raw:
        return None, ''
    try:
        value = float(raw)
    except ValueError:
        return None, f'{label} must be a number.'
    if value != int(value):
        return None, f'{label} must be a whole number.'
    value = int(value)
    if value < minimum:
        return None, f'{label} must be at least {minimum}.'
    if value > MAX:
        return None, f'{label} is too large.'
    return value, ''


def clean(post):
    """(settings, error). Empty fields are left out. The combination is checked, not only each number."""
    cfg = {}
    for key, label, minimum, _ in FIELDS:
        value, error = _int(post.get(key), label, minimum)
        if error:
            return None, error
        if value is not None:
            cfg[key] = value
    if not cfg:
        return {}, ''                                          # clearing the settings is allowed
    if 'threads' not in cfg:
        return None, 'Say how many threads (users) to run.'
    if 'loop_count' not in cfg and 'duration_s' not in cfg:
        return None, 'Give a loop count, or a duration to run for.'
    threads = cfg['threads']
    if cfg.get('max_concurrent', 0) > threads:
        return None, f'Max users at a time ({cfg["max_concurrent"]}) cannot be more than the number of threads ({threads}).'
    if cfg.get('simultaneous', 0) > threads:
        return None, f'Simultaneous hits ({cfg["simultaneous"]}) cannot be more than the number of threads ({threads}).'
    if 'max_concurrent' in cfg and cfg.get('simultaneous', 0) > cfg['max_concurrent']:
        return None, f'Simultaneous hits ({cfg["simultaneous"]}) cannot be more than the users active at a time ({cfg["max_concurrent"]}).'
    if 'duration_s' in cfg and cfg.get('ramp_up_s', 0) > cfg['duration_s']:
        return None, 'The ramp-up period cannot be longer than the duration.'
    return cfg, ''


def summary(cfg):
    """One line a person can read, or '' when nothing is set."""
    if not cfg:
        return ''
    bits = [f'{cfg["threads"]} user(s)']
    bits.append(f'ramp-up {cfg["ramp_up_s"]} s' if cfg.get('ramp_up_s') else 'all start together')
    bits.append(f'{cfg["loop_count"]} loop(s)' if cfg.get('loop_count') else f'for {cfg["duration_s"]} s')
    if cfg.get('max_concurrent'):
        bits.append(f'max {cfg["max_concurrent"]} at a time')
    if cfg.get('simultaneous'):
        bits.append(f'{cfg["simultaneous"]} hit together')
    if cfg.get('think_time_s'):
        bits.append(f'think {cfg["think_time_s"]} s')
    if cfg.get('start_delay_s'):
        bits.append(f'starts after {cfg["start_delay_s"]} s')
    return ', '.join(bits)


def plan(cfg):
    """What the settings mean in practice (derived, not measured): {users_every_s, total_iterations}."""
    if not cfg:
        return {}
    out = {}
    if cfg.get('ramp_up_s') and cfg['threads'] > 0:
        out['users_every_s'] = round(cfg['ramp_up_s'] / cfg['threads'], 3)
    if cfg.get('loop_count'):
        out['total_iterations'] = cfg['threads'] * cfg['loop_count']
    return out
