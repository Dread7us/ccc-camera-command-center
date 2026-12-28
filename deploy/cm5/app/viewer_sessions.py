"""Ephemeral, self-reported browser presence. Never counts HTTP/frame requests.

Peer IP and coarse browser/platform labels expire with the in-memory session.
No raw user agents, real device names, identities or persistent history are kept.
This is an operational estimate, not an authentication/audit mechanism.
"""
import portal_origins
import json
import ipaddress
import re
import threading
import time
from urllib.parse import urlsplit

TTL = 90
HIDDEN_TTL = 35
RECONNECT_AFTER = 25
MAX_SESSIONS = 256
MODES = ('live', 'still', 'paused', 'hidden')
PAGES = ('portal', 'overview')
CAMERAS = ('primary', 't-camera')
ID = re.compile(r'^[a-f0-9]{32}$')
CAMERA_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$')


def client_details(address='', user_agent=''):
    """Use the socket peer, never client JSON/forwarded headers or reverse DNS."""
    try:
        address = str(ipaddress.ip_address(str(address)))
    except ValueError:
        address = ''
    ua = str(user_agent)[:512]
    browser = next((label for token, label in (
        ('Edg/', 'Edge'), ('EdgiOS/', 'Edge'), ('OPR/', 'Opera'),
        ('Firefox/', 'Firefox'), ('FxiOS/', 'Firefox'), ('Chrome/', 'Chrome'),
        ('CriOS/', 'Chrome'), ('Safari/', 'Safari')) if token in ua), 'Unknown browser')
    platform = next((label for token, label in (
        ('iPad', 'iPadOS'), ('iPhone', 'iOS'), ('Android', 'Android'),
        ('Windows', 'Windows'), ('CrOS', 'ChromeOS'), ('Macintosh', 'macOS'),
        ('Linux', 'Linux')) if token in ua), 'Unknown platform')
    return {'address': address, 'browser': browser, 'platform': platform}


class Registry:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.entries = {}
        self.sequence = 0
        self.tokens = 40.0
        self.refilled = clock()

    def prune(self, now):
        for key in list(self.entries):
            lease = HIDDEN_TTL if self.entries[key]['mode'] == 'hidden' else TTL
            if now - self.entries[key]['seen'] >= lease:
                del self.entries[key]

    def update(self, data, *, address='', user_agent=''):
        if not isinstance(data, dict) or set(data) - {'id', 'action', 'mode', 'page', 'camera'}:
            raise ValueError('Invalid presence fields')
        key = data.get('id')
        if not isinstance(key, str) or not ID.fullmatch(key):
            raise ValueError('Invalid temporary session')
        action = data.get('action')
        if action not in ('heartbeat', 'leave'):
            raise ValueError('Invalid presence action')
        camera = data.get('camera')
        if action == 'heartbeat' and (data.get('mode') not in MODES or
                data.get('page') not in PAGES or not isinstance(camera, str) or
                not CAMERA_ID.fullmatch(camera)):
            raise ValueError('Invalid presence state')
        with self.lock:
            now = self.clock()
            self.prune(now)
            if action == 'leave':
                self.entries.pop(key, None)
                return
            old = self.entries.get(key)
            if old and now - old['seen'] < 0.5 and all(old[k] == data[k] for k in ('mode', 'page', 'camera')):
                return  # Bound updates without refreshing abusive heartbeats.
            if not old:
                self.tokens = min(40, self.tokens + max(0, now-self.refilled)*5)
                self.refilled = now
                if len(self.entries) >= MAX_SESSIONS or self.tokens < 1:
                    raise OverflowError('Viewer capacity reached; retry later')
                self.tokens -= 1
                self.sequence += 1
                old = {'started': now, 'number': self.sequence}
            self.entries[key] = {**old, **client_details(address, user_agent), 'seen': now, 'mode': data['mode'],
                                 'page': data['page'], 'camera': data['camera']}

    def snapshot(self):
        with self.lock:
            now = self.clock()
            self.prune(now)
            sessions = [{'number': e['number'], 'mode': e['mode'],
                         'page': e['page'], 'camera': e['camera'],
                         'durationSeconds': int(max(0, now-e['started'])),
                         'lastSeenSeconds': int(max(0, now-e['seen'])),
                         'address': e['address'], 'browser': e['browser'], 'platform': e['platform'],
                         'connection': 'reconnecting' if now-e['seen'] > RECONNECT_AFTER else 'current'}
                        for e in self.entries.values()]
        sessions.sort(key=lambda e: e['number'])
        counts = {mode: sum(e['mode'] == mode for e in sessions) for mode in MODES}
        # Physical camera IDs are discovered at runtime (for example,
        # libcamera-<stable-id> and pixy2-<stable-id>). Keep legacy buckets
        # for older clients while reporting every currently observed camera.
        camera_ids = sorted(set(CAMERAS) | {e['camera'] for e in sessions})
        cameras = {cam: {mode: sum(e['camera'] == cam and e['mode'] == mode
                                  for e in sessions) for mode in MODES} for cam in camera_ids}
        return {'active': counts['live']+counts['still'], 'total': len(sessions),
                'counts': counts, 'cameras': cameras, 'sessions': sessions,
                'expiresAfterSeconds': TTL, 'heartbeatSeconds': 10,
                'hiddenExpiresAfterSeconds': HIDDEN_TTL,
                'networkAddresses': len({e['address'] for e in sessions if e['address']}),
                'reconnecting': sum(e['connection'] == 'reconnecting' for e in sessions),
                'capacity': MAX_SESSIONS}


REGISTRY = Registry()


def handle(handler, allowed):
    """POST only, exact trusted browser origin, small non-secret JSON body.

    text/plain avoids extending existing CORS OPTIONS/header permissions. Browser
    Origin is mandatory; GET health/frame probes cannot create viewing sessions.
    Existing portal auth/control handlers are not changed or bypassed.
    """
    if urlsplit(handler.path).path != '/monitor/viewer':
        return False
    origin = handler.headers.get('Origin', '')
    host = handler.headers.get('Host', '')
    valid_origin = (origin in allowed or portal_origins.allowed(origin)) or (bool(host) and origin in ('http://'+host, 'https://'+host))

    def respond(status, payload):
        body = json.dumps(payload, separators=(',', ':')).encode()
        handler.send_response(status)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(body)))
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('Vary', 'Origin')
        if valid_origin:
            handler.send_header('Access-Control-Allow-Origin', origin)
        handler.send_header('Connection', 'close')
        handler.close_connection = True
        handler.end_headers()
        handler.wfile.write(body)

    if not valid_origin:
        respond(403, {'error': 'Trusted browser origin required'})
        return True
    try:
        length = int(handler.headers.get('Content-Length', '0'))
        if handler.headers.get('Transfer-Encoding') or not 0 < length <= 512:
            respond(413, {'error': 'Presence body must be 1-512 bytes'})
            return True
        if handler.headers.get('Content-Type', '').split(';')[0].strip() != 'text/plain':
            respond(415, {'error': 'Expected text/plain JSON'})
            return True
        # Bound body reads; this request carries at most a few hundred bytes.
        handler.connection.settimeout(2)
        raw = handler.rfile.read(length)
        if len(raw) != length:
            raise ValueError('Incomplete presence body')
        peer = getattr(handler, 'client_address', ('', 0))[0]
        REGISTRY.update(json.loads(raw), address=peer, user_agent=handler.headers.get('User-Agent', ''))
        respond(200, {'ok': True})
    except OverflowError:
        respond(429, {'error': 'Viewer capacity reached; retry later'})
    except (ValueError, TypeError, UnicodeError, OSError):
        respond(400, {'error': 'Invalid presence message'})
    return True
