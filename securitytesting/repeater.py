"""Burp-Repeater-style manual request tool: build one HTTP request by hand, send it, read the full response, change it and send
again. Only ever talks to a host that is an authorized target (checked by the view, not here). Login is optional and uses the
same cookie jar as the request that follows, so the request is sent as that logged-in user."""
import time
import urllib.error
import urllib.request

from . import linkcheck

MAX_BODY = 200_000


def parse_headers(text):
    """'Name: value' per line -> dict. Blank lines and lines without ':' are ignored."""
    headers = {}
    for line in (text or '').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or ':' not in line:
            continue
        k, _, v = line.partition(':')
        k = k.strip()
        if k:
            headers[k] = v.strip()
    return headers


def send(url, method, headers_text, body, username='', password='', login_url='', verify_ssl=True, timeout=20):
    """-> dict(ok, message, logged_in, status, headers, body, truncated, ms, final_url)."""
    client = linkcheck.Client(timeout=timeout, verify_ssl=verify_ssl)
    logged_in = False
    if username:
        ok, msg, _ = linkcheck.login(client, url, username, password, login_url)
        if not ok:
            return {'ok': False, 'message': msg, 'logged_in': False}
        logged_in = True
    headers = {'User-Agent': linkcheck.UA, **parse_headers(headers_text)}
    data = body.encode('utf-8') if body else None
    method = (method or 'GET').upper()
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    t0 = time.time()
    try:
        with client.opener.open(req, timeout=timeout) as r:
            raw = r.read(MAX_BODY + 1)
            status, resp_headers, charset = r.status, list(r.headers.items()), r.headers.get_content_charset()
            final_url = r.geturl()
    except urllib.error.HTTPError as e:
        raw = e.read(MAX_BODY + 1)
        status, resp_headers, charset = e.code, list(e.headers.items()), e.headers.get_content_charset()
        final_url = e.geturl() or url
        e.close()
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return {'ok': False, 'message': linkcheck._reason(getattr(e, 'reason', e)), 'logged_in': logged_in}
    except Exception as e:      # noqa: BLE001 - a manual tool reports, it never crashes the page
        return {'ok': False, 'message': f'{type(e).__name__}: {e}'[:300], 'logged_in': logged_in}
    ms = round((time.time() - t0) * 1000)
    truncated = len(raw) > MAX_BODY
    try:
        body_text = raw[:MAX_BODY].decode(charset or 'utf-8', errors='replace')
    except (LookupError, TypeError):
        body_text = raw[:MAX_BODY].decode('utf-8', errors='replace')
    return {'ok': True, 'message': '', 'logged_in': logged_in, 'status': status, 'headers': resp_headers, 'body': body_text,
            'truncated': truncated, 'ms': ms, 'final_url': final_url}
