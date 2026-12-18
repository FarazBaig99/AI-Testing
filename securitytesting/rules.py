"""The rules of Security Testing that do not depend on a database: the finding lifecycle, how risk is calculated, and
how secrets are removed from evidence. Everything a person can configure has a documented default here.

Honest-data rule: a number that cannot be worked out from real inputs is None ("Not available"). There is no single
made-up "security score": the overview shows counts and the sum of risk points of the open findings instead."""
import re

OWASP_2025 = ['A01:2025 Broken Access Control', 'A02:2025 Security Misconfiguration', 'A03:2025 Software Supply Chain Failures',
              'A04:2025 Cryptographic Failures', 'A05:2025 Injection', 'A06:2025 Insecure Design', 'A07:2025 Authentication Failures',
              'A08:2025 Software or Data Integrity Failures', 'A09:2025 Security Logging and Alerting Failures',
              'A10:2025 Mishandling of Exceptional Conditions']
# What every OWASP string ever written into SecFinding.owasp or a scanner's Issue(owasp=...) (the 2021-named list this app used
# before) becomes under the 2025 edition. Used once by migration 0006 to remap saved data, and as the single source every
# scanner and view now imports from instead of repeating the 2021 strings.
OWASP_2021_TO_2025 = {
    'A01 Broken Access Control': 'A01:2025 Broken Access Control',
    'A05 Security Misconfiguration': 'A02:2025 Security Misconfiguration',
    'A06 Vulnerable and Outdated Components': 'A03:2025 Software Supply Chain Failures',
    'A02 Cryptographic Failures': 'A04:2025 Cryptographic Failures',
    'A03 Injection': 'A05:2025 Injection',
    'A04 Insecure Design': 'A06:2025 Insecure Design',
    'A07 Identification and Authentication Failures': 'A07:2025 Authentication Failures',
    'A08 Software and Data Integrity Failures': 'A08:2025 Software or Data Integrity Failures',
    'A09 Security Logging and Monitoring Failures': 'A09:2025 Security Logging and Alerting Failures',
    'A10 Mishandling of Exceptional Conditions': 'A10:2025 Mishandling of Exceptional Conditions',
}

SEVERITIES = ['Critical', 'High', 'Medium', 'Low', 'Info']
AREAS = [('web', 'Web application'), ('api', 'API'), ('database', 'Database'), ('infrastructure', 'Infrastructure'), ('code', 'Code & dependencies')]
AREA_NAMES = dict(AREAS)
ENVIRONMENTS = ['DEV', 'SIT', 'QA', 'UAT', 'Production']

STATUSES = ['New', 'Under Review', 'Confirmed', 'Assigned', 'In Remediation', 'Ready for Retest', 'Fixed', 'Closed',
            'Reopened', 'False Positive', 'Risk Accepted', 'Duplicate', 'Not Applicable']
OPEN = ['New', 'Under Review', 'Confirmed', 'Assigned', 'In Remediation', 'Ready for Retest', 'Reopened']
RESOLVED = ['Fixed', 'Closed']
SET_ASIDE = ['False Positive', 'Risk Accepted', 'Duplicate', 'Not Applicable']

# status -> the statuses a person may move it to by hand. Fixed / Reopened after a retest come from the retest result only.
TRANSITIONS = {
    'New': ['Under Review', 'Confirmed', 'False Positive', 'Duplicate', 'Not Applicable'],
    'Under Review': ['Confirmed', 'False Positive', 'Duplicate', 'Not Applicable', 'Risk Accepted'],
    'Confirmed': ['Assigned', 'In Remediation', 'False Positive', 'Risk Accepted', 'Duplicate', 'Not Applicable'],
    'Assigned': ['In Remediation', 'Confirmed', 'Risk Accepted'],
    'In Remediation': ['Ready for Retest', 'Assigned', 'Risk Accepted'],
    'Ready for Retest': [],
    'Fixed': ['Closed', 'Reopened'],
    'Closed': ['Reopened'],
    'Reopened': ['Confirmed', 'Assigned', 'In Remediation', 'False Positive', 'Risk Accepted'],
    'False Positive': ['Reopened'],
    'Risk Accepted': ['Reopened'],
    'Duplicate': ['Reopened'],
    'Not Applicable': ['Reopened'],
}
NEEDS_REASON = {'False Positive', 'Risk Accepted', 'Duplicate', 'Not Applicable', 'Reopened'}


def can_move(current, target):
    return target in TRANSITIONS.get(current, [])


# ------------------------------------------------------------------ risk
DEFAULT_CONFIG = {
    'severity_base': {'Critical': 10, 'High': 7.5, 'Medium': 5, 'Low': 2.5, 'Info': 0.5},
    'weights': {'exploitability': 0.4, 'exposure': 0.3, 'criticality': 0.3},
    'remediation_days': {'Critical': 7, 'High': 30, 'Medium': 90, 'Low': 180, 'Info': 365},
    'bands': {'Critical': 7.5, 'High': 5, 'Medium': 2.5},          # a risk score at or above this value is in that band, else Low
}
FACTORS = [('exploitability', 'Exploitability'), ('exposure', 'External exposure'), ('criticality', 'Asset criticality')]

METHOD_TEXT = (
    'Risk score = base points of the severity x (w1 x exploitability + w2 x exposure + w3 x asset criticality) / 5. '
    'Each factor is rated 1 (low) to 5 (high) by the reviewer. If a factor is not rated, the risk score is Not available '
    '(it is never guessed). CVSS is the technical severity and is kept separately: it is not the business risk.')


def full_config(saved):
    cfg = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
    for key, value in (saved or {}).items():
        if key in cfg and isinstance(value, dict):
            cfg[key].update(value)
    return cfg


def risk_score(severity, exploitability, exposure, criticality, cfg=None):
    """The business risk (0-10) or None when a factor was not rated."""
    cfg = cfg or DEFAULT_CONFIG
    factors = {'exploitability': exploitability, 'exposure': exposure, 'criticality': criticality}
    if severity not in cfg['severity_base'] or any(v is None for v in factors.values()):
        return None
    w = cfg['weights']
    mix = sum(float(w[k]) * int(factors[k]) for k in factors) / 5
    return round(float(cfg['severity_base'][severity]) * mix, 1)


def risk_level(score, cfg=None):
    if score is None:
        return None
    bands = (cfg or DEFAULT_CONFIG)['bands']
    for name in ('Critical', 'High', 'Medium'):
        if score >= float(bands[name]):
            return name
    return 'Low'


def clean_config(post):
    """(config, error) from the settings form. Weights must add up to 1; every number must be sensible."""
    cfg = full_config(None)
    try:
        for s in SEVERITIES:
            base = float(post.get(f'base_{s}', cfg['severity_base'][s]))
            days = int(float(post.get(f'days_{s}', cfg['remediation_days'][s])))
            if not 0 <= base <= 10:
                return None, f'Base points of {s} must be between 0 and 10.'
            if not 1 <= days <= 3650:
                return None, f'Remediation days of {s} must be between 1 and 3650.'
            cfg['severity_base'][s], cfg['remediation_days'][s] = base, days
        for key, _ in FACTORS:
            weight = float(post.get(f'weight_{key}', cfg['weights'][key]))
            if not 0 <= weight <= 1:
                return None, 'A weight must be between 0 and 1.'
            cfg['weights'][key] = weight
        for name in ('Critical', 'High', 'Medium'):
            cfg['bands'][name] = float(post.get(f'band_{name}', cfg['bands'][name]))
    except ValueError:
        return None, 'Every value must be a number.'
    if abs(sum(cfg['weights'].values()) - 1) > 0.001:
        return None, f'The three weights add up to {round(sum(cfg["weights"].values()), 3)}. They must add up to exactly 1.'
    b = cfg['bands']
    if not b['Critical'] > b['High'] > b['Medium'] > 0:
        return None, 'The risk bands must go down: Critical above High above Medium above 0.'
    return cfg, ''


# ------------------------------------------------------------------ evidence redaction
_REDACTIONS = [
    (re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)', re.S), '[REDACTED PRIVATE KEY]'),
    (re.compile(r'(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}'), r'\1 [REDACTED]'),
    (re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*'), '[REDACTED JWT]'),
    (re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'), '[REDACTED AWS KEY]'),
    (re.compile(r'(?i)(://[^/\s:@]+:)[^@\s/]+@'), r'\1[REDACTED]@'),
    (re.compile(r'(?i)("?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|authorization|cookie|set-cookie)"?\s*[:=]\s*)("[^"]*"|\'[^\']*\'|(?!\[REDACTED)[^\s,;&]+)'),
     r'\1[REDACTED]'),
]


def redact(text):
    """Evidence must never carry a real secret. Returns (clean_text, how_many_were_removed)."""
    count = 0
    for pattern, repl in _REDACTIONS:
        text, n = pattern.subn(repl, text or '')
        count += n
    return text, count
