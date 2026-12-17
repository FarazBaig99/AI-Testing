"""Sends a workspace request (Postman-style spec) and returns the response for the response viewer.

A spec is a dict:
    method, url, params, headers, auth, body_mode, raw_language, body, form_data, urlencoded,
    graphql_query, graphql_variables, verify_ssl
Key/value lists are [{key, value, enabled}] (form_data rows also have type: text|file).
"""
import base64
import http.client
import json
import ssl
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPCookieProcessor, HTTPSHandler, Request, build_opener

from .models import BASE_URL_VAR
from .parsers import is_empty_body

TIMEOUT = 30
MAX_BODY = 5 * 1024 * 1024
RAW_TYPES = {'text': 'text/plain', 'javascript': 'application/javascript', 'json': 'application/json',
             'html': 'text/html', 'xml': 'application/xml'}
NO_BODY_METHODS = ('GET', 'HEAD')
FIXED_TYPE_MODES = ('form-data', 'urlencoded', 'graphql')
TEXT_HINTS = ('text/', 'json', 'xml', 'javascript', 'html', 'x-www-form-urlencoded', 'graphql')


class RequestError(Exception):
    pass


def rows(items):
    """Enabled rows with a key, as (key, value) pairs."""
    return [(r.get('key', '').strip(), r.get('value', '')) for r in items or []
            if r.get('enabled', True) and r.get('key', '').strip()]


def resolve_url(url, env):
    url = (url or '').strip()
    if env is not None:
        url = env.resolve(url)
    elif BASE_URL_VAR in url:
        raise RequestError('The URL uses {{baseUrl}} but no environment is attached to this request.')
    if not url:
        raise RequestError('Enter a request URL.')
    if '://' not in url:
        url = 'http://' + url
    if urlsplit(url).scheme not in ('http', 'https') or not urlsplit(url).netloc:
        raise RequestError(f'Invalid URL: {url}')
    return _safe_url(url)


def _safe_url(url):
    """Percent-encode the characters http.client forbids (spaces, control characters) in the path and query,
    so a param like `Guid id=1` is sent as `Guid%20id=1` instead of crashing. Anything already valid or
    already percent-encoded is left as it is (`%` stays safe, so nothing is double-encoded)."""
    p = urlsplit(url)
    path = quote(p.path, safe="/%:@-._~!$&'()*+,;=")
    query = quote(p.query, safe="%:@-._~!$&'()*+,;=/?")
    fragment = quote(p.fragment, safe="%:@-._~!$&'()*+,;=/?")
    return urlunsplit((p.scheme, p.netloc, path, query, fragment))


def _multipart(form_rows, files):
    boundary = '----BaigNova' + uuid.uuid4().hex
    out = []
    for i, r in enumerate(form_rows or []):
        key = r.get('key', '').strip()
        if not r.get('enabled', True) or not key:
            continue
        out.append(f'--{boundary}\r\n'.encode())
        upload = files.get(f'file_{i}') if r.get('type') == 'file' else None
        if upload is not None:
            out.append(f'Content-Disposition: form-data; name="{key}"; filename="{upload.name}"\r\n'.encode())
            out.append(f'Content-Type: {getattr(upload, "content_type", None) or "application/octet-stream"}\r\n\r\n'
                       .encode())
            out.append(upload.read())
        else:
            out.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
            out.append(str(r.get('value', '')).encode())
        out.append(b'\r\n')
    out.append(f'--{boundary}--\r\n'.encode())
    return b''.join(out), f'multipart/form-data; boundary={boundary}'


def build(spec, env=None, files=None):
    """(method, url, headers, data) ready for urllib."""
    files = files or {}
    method = (spec.get('method') or 'GET').upper()
    url = resolve_url(spec.get('url'), env)
    headers = {k: env.resolve(v) if env else v for k, v in rows(spec.get('headers'))}
    names = {k.lower() for k in headers}

    auth = spec.get('auth') or {}
    kind = auth.get('type', 'none')
    if kind == 'bearer' and auth.get('token') and 'authorization' not in names:
        headers['Authorization'] = f"Bearer {auth['token']}"
    elif kind == 'basic' and 'authorization' not in names:
        pair = f"{auth.get('username', '')}:{auth.get('password', '')}".encode()
        headers['Authorization'] = 'Basic ' + base64.b64encode(pair).decode()
    elif kind == 'apikey' and auth.get('key'):
        if auth.get('add_to') == 'query':
            url += ('&' if '?' in url else '?') + urlencode({auth['key']: auth.get('value', '')})
        else:
            headers[auth['key']] = auth.get('value', '')

    mode = spec.get('body_mode', 'none')
    data, content_type = None, None
    if mode == 'raw' and method in NO_BODY_METHODS and is_empty_body(spec.get('body')):
        pass                    # the {} / <root/> template of a GET is not sent
    elif mode == 'raw':
        data = (spec.get('body') or '').encode()
        content_type = RAW_TYPES.get(spec.get('raw_language'), 'text/plain')
    elif mode == 'urlencoded':
        data = urlencode(rows(spec.get('urlencoded'))).encode()
        content_type = 'application/x-www-form-urlencoded'
    elif mode == 'form-data':
        data, content_type = _multipart(spec.get('form_data'), files)
    elif mode == 'binary':
        upload = files.get('binary')
        if upload is None:
            raise RequestError('Choose a file for the binary body.')
        data = upload.read()
        content_type = getattr(upload, 'content_type', None) or 'application/octet-stream'
    elif mode == 'graphql':
        variables = (spec.get('graphql_variables') or '').strip()
        try:
            variables = json.loads(variables) if variables else {}
        except ValueError:
            raise RequestError('GraphQL variables must be valid JSON.')
        data = json.dumps({'query': spec.get('graphql_query') or '', 'variables': variables}).encode()
        content_type = 'application/json'
    if content_type and (mode in FIXED_TYPE_MODES or 'content-type' not in names):
        # form-data, urlencoded and GraphQL bodies only make sense with their own content type
        headers = {k: v for k, v in headers.items() if k.lower() != 'content-type'}
        headers['Content-Type'] = content_type
    return method, url, headers, data


def ssl_context(verify_ssl=True):
    context = ssl.create_default_context()
    if not verify_ssl:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _open(req, timeout, verify_ssl, jar=None):
    handlers = [HTTPSHandler(context=ssl_context(verify_ssl))]
    if jar is not None:              # cookie jar: send stored cookies, keep the ones the server sets
        handlers.append(HTTPCookieProcessor(jar))
    return build_opener(*handlers).open(req, timeout=timeout)


def guess_language(content_type, body):
    ct = (content_type or '').lower()
    for lang, hint in (('json', 'json'), ('xml', 'xml'), ('html', 'html'), ('javascript', 'javascript')):
        if hint in ct:
            return lang
    head = body.lstrip()[:1]
    if head in ('{', '['):
        return 'json'
    if head == '<':
        return 'html' if '<html' in body[:500].lower() else 'xml'
    return 'text'


def _response(resp, started):
    try:
        raw = resp.read(MAX_BODY + 1)
    except http.client.IncompleteRead as exc:
        # the server declared a Content-Length but closed the connection before sending that much (seen on
        # error responses through some gateways/proxies) - use what was actually received instead of crashing
        raw = exc.partial
    ms = int((time.monotonic() - started) * 1000)
    truncated = len(raw) > MAX_BODY
    raw = raw[:MAX_BODY]
    headers = list(resp.headers.items()) if resp.headers else []
    content_type = resp.headers.get('Content-Type', '') if resp.headers else ''
    charset = resp.headers.get_content_charset() if resp.headers and hasattr(resp.headers, 'get_content_charset') else None
    is_text = not raw or any(h in content_type.lower() for h in TEXT_HINTS)
    if not is_text:
        try:
            body = raw.decode(charset or 'utf-8')
            is_text = True
        except UnicodeDecodeError:
            body = f'(binary content, {len(raw)} bytes, {content_type or "unknown type"})'
    if is_text:
        body = raw.decode(charset or 'utf-8', errors='replace')
    return {'ok': True, 'status': resp.status, 'reason': getattr(resp, 'reason', '') or '', 'ms': ms,
            'size': len(raw), 'headers': headers, 'content_type': content_type, 'body': body,
            'language': guess_language(content_type, body) if is_text else 'text', 'truncated': truncated}


def send(spec, env=None, files=None, opener=None, jar=None, rmq=True):
    """Send the request; never raises. Returns the response dict or {'ok': False, 'error': ...}.

    When `rmq` is true (the default) and `env` maps a queue to this URL (see rmq.find_queue_map), the send is
    watched: result['rmq'] then carries what RabbitMQ's counters/tracing saw around the call (see rmq.watch).
    Callers that create many requests per second (load/performance runs) should pass rmq=False.
    """
    started = time.monotonic()
    try:
        method, url, headers, data = build(spec, env, files)
    except RequestError as exc:
        return {'ok': False, 'error': str(exc), 'ms': 0}

    def _do():
        req = Request(url, data=data, headers=headers, method=method)
        try:
            verify = spec.get('verify_ssl', True)
            resp = (opener or _open)(req, TIMEOUT, verify) if jar is None else (opener or _open)(req, TIMEOUT, verify, jar=jar)
            with resp:
                result = _response(resp, started)
        except HTTPError as exc:
            result = _response(exc, started)
        except (URLError, OSError, ValueError, http.client.HTTPException) as exc:
            reason = getattr(exc, 'reason', exc)
            text = str(reason)
            if isinstance(reason, ssl.SSLError) or 'CERTIFICATE' in text.upper():
                text += ' (turn off SSL certificate verification in Settings to send anyway)'
            elif 'timed out' in text:
                text = f'Request timed out after {TIMEOUT} s'
            return {'ok': False, 'error': f'Could not send request: {text}', 'url': url,
                    'ms': int((time.monotonic() - started) * 1000)}
        except Exception as exc:    # last resort: a send must never raise, so the UI gets a body and a diagnosis
            return {'ok': False, 'error': f'Could not send request: {exc}', 'url': url,
                    'ms': int((time.monotonic() - started) * 1000)}
        result['url'] = url
        result['method'] = method
        return result

    if not rmq or env is None:
        return _do()
    from . import rmq as rmq_mod
    result, watch_out = rmq_mod.watch(env, url, (data or b'').decode('utf-8', errors='replace'), _do)
    if watch_out is not None:
        result['rmq'] = watch_out
    return result
