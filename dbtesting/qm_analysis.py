"""Turns a session's events into the timeline (UI action -> API calls -> SQL) and the findings (slow, repeated,
writes). The link between an action and a statement is by time: statements seen after an action and before the next
one are shown under it. Without a correlation id passed through the application that link is PROBABLE, not proven."""
import re

from .qm_adapters import redact

REPEAT_AT = 5            # the same statement this many times under one action is worth a look
LINK_SECONDS = 15        # a statement this long after the last action no longer belongs to it
WRITE_OPS = {'INSERT', 'UPDATE', 'DELETE', 'MERGE'}


def normalize(sql):
    return re.sub(r'\s+', ' ', redact(sql or '')).lower()


def build(session, events):
    """{actions, findings, totals} from QmEvent rows (ordered)."""
    actions, current = [], None
    background = {'id': 0, 'label': 'No UI action (background or before the first click)', 'at': None, 'api': [], 'sql': []}
    for ev in events:
        data = ev.data or {}
        if ev.kind == 'ui':
            if data.get('action') == 'change' and current and current['label'].startswith('change') \
                    and current['label'] == _ui_label(data):
                continue                                 # one entry per typed-into field, not one per keystroke
            current = {'id': ev.pk, 'label': _ui_label(data), 'at': ev.at, 'page': data.get('page', ''), 'api': [], 'sql': []}
            actions.append(current)
            continue
        if ev.kind not in ('api', 'sql'):
            continue
        owner = current if current and (ev.at - current['at']).total_seconds() <= LINK_SECONDS else background
        owner[ev.kind].append(dict(data, id=ev.pk, at=ev.at))
    if background['api'] or background['sql']:
        actions.insert(0, background)
    findings, totals = [], {'queries': 0, 'ms': 0.0, 'writes': 0, 'actions': len([a for a in actions if a['id']])}
    for action in actions:
        read, written, ms, count = [], [], 0.0, 0
        seen = {}
        for q in action['sql']:
            count += q['executions']
            ms += q['ms'] * q['executions']
            seen.setdefault(normalize(q['sql']), []).append(q)
            (written if q['op'] in WRITE_OPS else read).extend(t for t in q['tables'] if t)
            if q['ms'] >= session.slow_ms:
                findings.append({'type': 'slow', 'severity': 'high', 'action': action['label'], 'ref': q['id'],
                                 'text': f'Slow query: {q["ms"]:.0f} ms (limit {session.slow_ms} ms) - {q["sql"][:140]}'})
        for key, qs in seen.items():
            n = sum(q['executions'] for q in qs)
            if n >= REPEAT_AT:
                findings.append({'type': 'repeated', 'severity': 'medium', 'action': action['label'], 'ref': qs[0]['id'],
                                 'text': f'The same statement ran {n} times under this action (possible N+1 or '
                                         f'duplicate query): {qs[0]["sql"][:140]}'})
        action['summary'] = {'queries': count, 'ms': round(ms, 1), 'tables_read': sorted(set(read)),
                             'tables_written': sorted(set(written))}
        totals['queries'] += count
        totals['ms'] += ms
        totals['writes'] += sum(q['executions'] for q in action['sql'] if q['op'] in WRITE_OPS)
    totals['ms'] = round(totals['ms'], 1)
    return {'actions': actions, 'findings': findings, 'totals': totals}


def _ui_label(data):
    verb = {'click': 'click', 'change': 'change', 'submit': 'submit', 'open page': 'open'}.get(data.get('action'), data.get('action', ''))
    return f'{verb} "{data.get("target", "")}"' if data.get('target') else verb
