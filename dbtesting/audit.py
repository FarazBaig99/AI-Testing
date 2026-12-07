"""Audit trail of every statement the platform sends to a database. Written by the executor, never by callers, so no
path can forget it. SQL is stored with its literal values hidden (the same redaction the Query Manager uses), and a
failure to write the audit row never stops or changes the statement's own result."""
import logging

from .models import AuditLog

log = logging.getLogger(__name__)


def record(connection, sql, outcome, source='studio', user=None, reason='', rows=None, ms=None):
    try:
        from .qm_adapters import classify, redact        # imported here: qm_adapters imports the executor, which imports this
        text = redact(sql or '')
        AuditLog.objects.create(
            project_id=connection.project_id, connection=connection, connection_name=connection.name[:100],
            user=user if getattr(user, 'pk', None) else None, username=(getattr(user, 'username', '') or '')[:150],
            source=source[:20], operation=classify(sql or '', None)[0][:20], sql_text=text[:2000], outcome=outcome,
            reason=(reason or '')[:500], rows=rows, ms=ms)
    except Exception:                        # the audit row must never break the real work
        log.exception('Could not write the audit row')
