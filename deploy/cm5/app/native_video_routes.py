"""Read-only, fixed loopback routes for the selected camera's native video."""
import portal_origins
import json
import logging
import urllib.parse
import urllib.request

ORIGINS = frozenset()  # No installation-specific fallback origins.
ROUTES = {'/controls/video-state': '/stream-state',
          '/controls/stream.mjpg': '/stream.mjpg',
          '/controls/live.mp4': '/live.mp4',
          '/controls/recording.mkv': '/recording.mkv'}
LOGGER = logging.getLogger(__name__)


def install(handler):
    previous = handler.do_GET

    def native_get(self):
        route = urllib.parse.urlsplit(self.path).path
        target = ROUTES.get(route)
        if target is None:
            return previous(self)
        sent = False
        try:
            with urllib.request.urlopen('http://127.0.0.1:8091' + target, timeout=8 if target == '/live.mp4' else 4) as response:
                content_type = response.headers.get_content_type()
                expected = ('application/json' if target == '/stream-state' else
                            'video/x-matroska' if target == '/recording.mkv' else
                            'video/mp4' if target == '/live.mp4' else
                            'multipart/x-mixed-replace')
                if content_type != expected:
                    raise OSError('Unexpected native stream response')
                if target == '/stream-state':
                    body = response.read(65537)
                    if len(body) > 65536:
                        raise ValueError('Oversized native video state')
                    state = json.loads(body)
                    if not isinstance(state, dict) or state.get('available') is not True:
                        raise ValueError('Native camera frames are unavailable')
                else:
                    body = response.read1(65536)
                    if target == '/recording.mkv':
                        while body and len(body) < 4:
                            more = response.read1(65536)
                            if not more:
                                break
                            body += more
                    if not body or target == '/recording.mkv' and not body.startswith(b'\x1a\x45\xdf\xa3'):
                        raise ValueError('Native video did not return valid headers')
                self.connection.settimeout(5)
                self.send_response(200)
                self.send_header('Content-Type', expected + ('; boundary=frame' if target == '/stream.mjpg' else ''))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Vary', 'Origin')
                origin = self.headers.get('Origin', '')
                if (origin in ORIGINS or portal_origins.allowed(origin)):
                    self.send_header('Access-Control-Allow-Origin', origin)
                if target == '/stream-state':
                    self.send_header('Content-Length', str(len(body)))
                else:
                    self.send_header('Connection', 'close')
                self.end_headers()
                sent = True
                self.wfile.write(body)
                self.wfile.flush()
                if target == '/stream-state':
                    return
                while True:
                    body = response.read1(65536)
                    if not body:
                        break
                    self.wfile.write(body)
                    self.wfile.flush()
        except (OSError, ValueError) as error:
            if not sent:
                self.send_bytes(503, 'application/json', b'{"error":"Native camera video unavailable; retry shortly"}')
            elif not isinstance(error, (BrokenPipeError, ConnectionResetError)):
                LOGGER.warning('Native %s proxy interrupted: %s', target, error)
        finally:
            if target != '/stream-state':
                self.close_connection = True

    handler.do_GET = native_get
