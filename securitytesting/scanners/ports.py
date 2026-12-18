"""Port and service scanner (what Nmap's connect scan does): which TCP ports answer, what they say, and which of them should not be open."""
import socket
from concurrent.futures import ThreadPoolExecutor

from .base import Issue, Report

# port: (service, severity if exposed or None, why it matters)
KNOWN = {
    21: ('FTP', 'Medium', 'FTP sends passwords and files in clear text.'),
    22: ('SSH', None, ''), 23: ('Telnet', 'High', 'Telnet sends everything, including passwords, in clear text.'),
    25: ('SMTP', None, ''), 53: ('DNS', None, ''), 80: ('HTTP', None, ''), 110: ('POP3', 'Low', 'POP3 without TLS sends mail passwords in clear text.'),
    111: ('RPC', 'Medium', 'RPC portmapper exposes internal services.'), 135: ('MS-RPC', 'High', 'Windows RPC should not be reachable from outside.'),
    139: ('NetBIOS', 'High', 'NetBIOS file sharing should not be reachable from outside.'),
    143: ('IMAP', 'Low', 'IMAP without TLS sends mail passwords in clear text.'), 443: ('HTTPS', None, ''),
    445: ('SMB', 'High', 'SMB file sharing is a common target of worms and ransomware.'),
    993: ('IMAPS', None, ''), 995: ('POP3S', None, ''),
    1433: ('MS SQL Server', 'High', 'A database port is reachable. Databases should only accept connections from the application servers.'),
    1521: ('Oracle DB', 'High', 'A database port is reachable. Databases should only accept connections from the application servers.'),
    2375: ('Docker API', 'Critical', 'The unencrypted Docker API gives full control of the host to anyone who can reach it.'),
    3306: ('MySQL', 'High', 'A database port is reachable. Databases should only accept connections from the application servers.'),
    3389: ('RDP', 'High', 'Remote Desktop exposed to the network is a prime target of brute force and ransomware.'),
    5432: ('PostgreSQL', 'High', 'A database port is reachable. Databases should only accept connections from the application servers.'),
    5900: ('VNC', 'High', 'VNC remote screens are often weakly protected.'),
    6379: ('Redis', 'High', 'Redis usually has no password and allows commands to anyone who connects.'),
    8000: ('HTTP (alt)', None, ''), 8080: ('HTTP (alt)', None, ''), 8443: ('HTTPS (alt)', None, ''),
    9200: ('Elasticsearch', 'High', 'Elasticsearch often serves its data without any login.'),
    11211: ('Memcached', 'High', 'Memcached has no login and can be abused for data theft and amplification attacks.'),
    27017: ('MongoDB', 'High', 'A database port is reachable. Databases should only accept connections from the application servers.'),
}
COMMON = sorted(KNOWN)
MAX_PORTS = 2000


def parse_ports(text):
    """'22,80,8000-8100' -> sorted list; '' or 'common' -> COMMON. Raises ValueError with a readable message."""
    text = (text or '').strip().lower()
    if text in ('', 'common'):
        return COMMON
    ports = set()
    for part in text.split(','):
        part = part.strip()
        if not part:
            continue
        lo, _, hi = part.partition('-')
        try:
            a, b = int(lo), int(hi or lo)
        except ValueError:
            raise ValueError(f'"{part}" is not a port or a range like 8000-8100.') from None
        if not (1 <= a <= b <= 65535):
            raise ValueError(f'"{part}" is outside 1-65535.')
        ports.update(range(a, b + 1))
    if len(ports) > MAX_PORTS:
        raise ValueError(f'At most {MAX_PORTS} ports per scan.')
    return sorted(ports)


def _probe(host, port, timeout):
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            banner = ''
            try:
                if port in (80, 8000, 8080):
                    s.sendall(b'HEAD / HTTP/1.0\r\nHost: ' + host.encode() + b'\r\n\r\n')
                banner = s.recv(200).decode('latin-1', 'replace').strip().splitlines()[0:2]
                banner = ' | '.join(banner)[:120]
            except (OSError, IndexError):
                pass
            return port, True, banner
    except OSError:
        return port, False, ''


def scan(host, ports=None, timeout=1.0, workers=60, should_stop=lambda: False):
    rep = Report()
    ports = ports or COMMON
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        rep.not_run('Resolve host name', f'"{host}" could not be resolved.')
        return rep
    rep.info('Target', f'{host} ({ip}), {len(ports)} TCP port(s) tried')
    open_ports = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for port, is_open, banner in pool.map(lambda p: _probe(ip, p, timeout) if not should_stop() else (p, False, ''), ports):
            if is_open:
                open_ports.append((port, banner))
    rep.info('Open ports', ', '.join(f"{p}/{KNOWN.get(p, ('unknown',))[0]}" + (f' [{b}]' if b else '') for p, b in open_ports) or 'none of the tried ports answered')
    for port, banner in open_ports:
        name, sev, why = KNOWN.get(port, ('unknown', None, ''))
        label = f'Port {port} ({name})'
        if sev:
            rep.failed(label, Issue(
                title=f'{name} service reachable on port {port}', severity=sev, area='infrastructure', asset=f'{host}:{port}',
                description=f'Port {port}/tcp ({name}) accepted a connection. {why}', owasp='A02:2025 Security Misconfiguration',
                impact='The service can be attacked directly from any place that can reach this address.',
                remediation='Close the port in the firewall or bind the service to an internal address. Keep it open only if it is needed, with strong authentication and encryption.',
                evidence=f'{host}:{port} open. Banner: {banner or "(none)"}', module='Port scan'), 'open and should not be exposed')
        else:
            rep.passed(label, 'open, expected service' + (f'. Banner: {banner}' if banner else ''))
    if not open_ports:
        rep.passed('Exposed services', 'no tried port is open')
    return rep
