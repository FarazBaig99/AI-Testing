"""RMQ Consumer Actions: watch-only verification that an API call was actually carried through RabbitMQ.

Never publishes to a queue and never consumes (acks) a real message. Two independent sources, mirroring
PSW ATAS's "RMQ Status" / "RMQ Consumer Actions":
  - counters   -> RabbitMQ's management HTTP API (did it arrive / get picked up / fail)
  - content    -> RabbitMQ's tracing exchange (amq.rabbitmq.trace), which carries a read-only copy of every
                  message published or delivered; we bind our own exclusive queue to it and never touch the
                  real one.

Both halves fail soft: a broken or unconfigured connection must never break the API call it is watching.
"""
import base64
import json
import re
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.utils import timezone

try:
    import pika
except ImportError:                 # the feature simply stays off until `pika` is installed
    pika = None

TIMEOUT = 10
SENSITIVE_KEYS = ('password', 'secret', 'token', 'pin', 'cnic', 'ssn', 'card', 'cvv', 'authorization',
                  'apikey', 'api_key', 'credential')
MASK = '••••'


def find_queue_map(env, url):
    """The queue (if any) this environment maps to the given resolved request URL, by substring on the URL."""
    if env is None or not url:
        return None
    for qm in env.rmq_queues.all():
        needle = (qm.path_contains or '').strip()
        if needle and needle.lower() in url.lower():
            return qm
    return None


# ---------- masking ----------

def _mask_value(key, value):
    low = (key or '').lower()
    return MASK if isinstance(value, str) and any(s in low for s in SENSITIVE_KEYS) else value


def _mask_obj(obj):
    if isinstance(obj, dict):
        return {k: (_mask_value(k, v) if not isinstance(v, (dict, list)) else _mask_obj(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_obj(v) for v in obj]
    return obj


_XML_TAG = re.compile(r'(<([\w:.-]+)([^>]*)>)([^<]*)(</\2>)')


def mask_text(body):
    """Best-effort masking of a JSON or XML payload's sensitive fields, for display only."""
    text = body or ''
    try:
        return json.dumps(_mask_obj(json.loads(text)), indent=2)
    except ValueError:
        pass

    def repl(m):
        open_tag, tag, attrs, content, close_tag = m.groups()
        masked = MASK if content.strip() and any(s in tag.lower() for s in SENSITIVE_KEYS) else content
        return open_tag + masked + close_tag
    return _XML_TAG.sub(repl, text)


# ---------- counters (management HTTP API) ----------

class RmqError(Exception):
    pass


def _console_get(conn, path):
    url = conn.console_url.rstrip('/') + path
    auth = base64.b64encode(f'{conn.console_user}:{conn.console_password}'.encode()).decode()
    req = Request(url, headers={'Authorization': f'Basic {auth}', 'Accept': 'application/json'})
    try:
        with urlopen(req, timeout=conn.timeout_s or TIMEOUT) as resp:
            return json.loads(resp.read().decode('utf-8', errors='replace'))
    except HTTPError as exc:
        raise RmqError(f'RabbitMQ console {exc.code}: {exc.reason}')
    except (URLError, OSError, ValueError) as exc:
        raise RmqError(f'Could not reach RabbitMQ console: {exc}')


def ping_console(conn):
    """Raises RmqError unless the management console answers (used by the "Test" button; proves the console
    credentials and address are right without needing any particular queue to exist yet)."""
    _console_get(conn, '/api/overview')


def fetch_counters(conn, queue_name):
    """{published, picked_up, acknowledged, pending, failures} for one queue, 0 where the broker has no stat yet."""
    vhost = (conn.vhost or '/').replace('/', '%2F') or '%2F'
    data = _console_get(conn, f'/api/queues/{vhost}/{queue_name}')
    stats = data.get('message_stats', {}) or {}
    return {
        'published': stats.get('publish', 0),
        'picked_up': stats.get('deliver_get', 0),
        'acknowledged': stats.get('ack', 0),
        'pending': data.get('messages_ready', 0),
    }


def counters_delta(before, after):
    return {k: (after.get(k, 0) - before.get(k, 0)) for k in ('published', 'picked_up', 'acknowledged')}


# ---------- content (tracing exchange) ----------

class TraceWatcher:
    """Binds a throw-away exclusive queue to amq.rabbitmq.trace for `deliver.<queue_name>` and collects whatever
    arrives. Never acks or republishes anything on the real queue; the temp queue is deleted on close()."""

    def __init__(self, conn, queue_name):
        if pika is None:
            raise RmqError('The "pika" package is not installed; message content watching is unavailable.')
        self.conn, self.queue_name = conn, queue_name
        self._connection = self._channel = self._temp_queue = None

    def open(self):
        params = pika.ConnectionParameters(
            host=self.conn.broker_host, port=self.conn.broker_port or 5672,
            virtual_host=self.conn.vhost or '/',
            credentials=pika.PlainCredentials(self.conn.watch_user, self.conn.watch_password),
            socket_timeout=self.conn.timeout_s or TIMEOUT,
            ssl_options=pika.SSLOptions(context=None) if self.conn.use_tls else None,
        )
        self._connection = pika.BlockingConnection(params)
        self._channel = self._connection.channel()
        # A broker-generated name (queue='') lands under the reserved "amq." prefix, which most brokers
        # explicitly deny "configure" on for restricted users. A name of our own choosing lets the watch
        # user be granted rights against a predictable pattern (e.g. "^baignova\\.watch\\.") instead.
        temp_name = f'baignova.watch.{self.queue_name}.{uuid.uuid4().hex[:12]}'
        result = self._channel.queue_declare(queue=temp_name, exclusive=True, auto_delete=True)
        self._temp_queue = result.method.queue
        self._channel.queue_bind(exchange='amq.rabbitmq.trace', queue=self._temp_queue,
                                 routing_key=f'deliver.{self.queue_name}')
        return self

    def collect(self, timeout_s):
        """Every message delivered to the queue while this watcher is open, newest last. Each trace copy is
        acked (it is our own exclusive queue, not the real one) so the broker can drop it."""
        out, deadline = [], time.monotonic() + timeout_s
        for method, properties, body in self._channel.consume(self._temp_queue, inactivity_timeout=1):
            if method is None:                           # inactivity tick
                if time.monotonic() > deadline:
                    break
                continue
            self._channel.basic_ack(method.delivery_tag)
            out.append({'body': body.decode('utf-8', errors='replace'), 'headers': dict(properties.headers or {})})
            if time.monotonic() > deadline:
                break
        return out

    def close(self):
        try:
            if self._channel:
                self._channel.cancel()
        except Exception:
            pass
        try:
            if self._connection:
                self._connection.close()
        except Exception:
            pass

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()


# ---------- correlation ----------

_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.\-]{3,}')


def _tokens(text):
    return {t for t in _TOKEN.findall(text or '') if not t.isdigit() or len(t) > 6}


def best_match(sent_body, candidates):
    """The candidate (from TraceWatcher.collect) that shares the most identifying tokens with the sent request
    body (ids, codes, names...), or the only candidate when there is exactly one."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    sent_tokens = _tokens(sent_body)
    return max(candidates, key=lambda c: len(sent_tokens & _tokens(c['body'])))


# ---------- orchestration ----------

def watch(env, url, sent_body, call):
    """Run `call()` (the actual HTTP send) while watching the queue mapped to `url`, if any is configured and
    reachable. Returns (result_of_call, watch_dict_or_None). Never raises: a broken RMQ setup only means no
    watch dict comes back, the API call itself still happens and its result is returned either way."""
    queue_map = find_queue_map(env, url)
    if queue_map is None:
        return call(), None
    conn = getattr(env, 'rmq_connection', None)
    if conn is None or not (conn.has_counters or conn.has_tracing):
        return call(), None

    watch_out = {'queue_map_id': queue_map.pk, 'status': 'no_message', 'published_delta': 0, 'picked_up_delta': 0,
                'acknowledged_delta': 0, 'failures_delta': 0, 'consumed_body': '', 'matched': False, 'error': ''}
    before = before_dlq = None
    if conn.has_counters:
        try:
            before = fetch_counters(conn, queue_map.queue_name)
        except RmqError as exc:
            watch_out['error'] = str(exc)
        try:
            before_dlq = fetch_counters(conn, queue_map.dlq)
        except RmqError:
            pass          # no failures queue on the broker yet: treated as zero failures

    watcher = None
    if conn.has_tracing:
        try:
            watcher = TraceWatcher(conn, queue_map.queue_name).open()
        except RmqError as exc:
            watch_out['error'] = watch_out['error'] or str(exc)

    try:
        result = call()
    finally:
        candidates = []
        if watcher is not None:
            try:
                candidates = watcher.collect(conn.timeout_s or TIMEOUT)
            except Exception as exc:
                watch_out['error'] = watch_out['error'] or f'Tracing read failed: {exc}'
            finally:
                watcher.close()
        if conn.has_counters and before is not None:
            try:
                after = fetch_counters(conn, queue_map.queue_name)
                watch_out.update({k + '_delta': v for k, v in counters_delta(before, after).items()})
            except RmqError as exc:
                watch_out['error'] = watch_out['error'] or str(exc)
            if before_dlq is not None:
                try:
                    after_dlq = fetch_counters(conn, queue_map.dlq)
                    watch_out['failures_delta'] = after_dlq['published'] - before_dlq['published']
                except RmqError:
                    pass

        if candidates:
            picked = best_match(sent_body, candidates)
            watch_out['consumed_body'] = mask_text(picked['body'])
            watch_out['matched'] = len(candidates) == 1 or bool(_tokens(sent_body) & _tokens(picked['body']))

        if watch_out['error']:
            watch_out['status'] = 'error'
        elif watch_out['failures_delta'] > 0:
            watch_out['status'] = 'failed'
        elif candidates or watch_out['picked_up_delta'] > 0:
            watch_out['status'] = 'passed'
        else:
            watch_out['status'] = 'no_message'
    return result, watch_out


def save_watch(watch_out, *, request_run=None, run_result=None):
    """Persist the dict `send()` attached to result['rmq'] (see watch()) as an RmqWatchResult, attached to
    whichever of request_run / run_result produced the call. No-op when there was nothing to watch."""
    if not watch_out:
        return None
    from .models import RmqQueueMap, RmqWatchResult
    return RmqWatchResult.objects.create(
        queue_map=RmqQueueMap.objects.filter(pk=watch_out.get('queue_map_id')).first(),
        request_run=request_run, run_result=run_result, status=watch_out.get('status', 'no_message'),
        published_delta=watch_out.get('published_delta', 0), picked_up_delta=watch_out.get('picked_up_delta', 0),
        acknowledged_delta=watch_out.get('acknowledged_delta', 0), failures_delta=watch_out.get('failures_delta', 0),
        consumed_body=watch_out.get('consumed_body', ''), matched=watch_out.get('matched', False),
        consumed_at=timezone.now() if watch_out.get('consumed_body') else None, error=watch_out.get('error', ''))
