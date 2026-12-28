"""Read-only, fixed loopback routes for the selected camera's native video."""
import portal_origins
import json
import logging
import urllib.parse
import urllib.request
import h264_wire
import re

ORIGINS = frozenset()  # No installation-specific fallback origins.
ROUTES = {'/controls/video-state': '/stream-state',
          '/controls/stream.mjpg': '/stream.mjpg',
          '/controls/live.mp4': '/live.mp4',
          '/controls/live.h264': '/live.h264',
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
            requested = {}
            if target == '/live.h264':
                requested = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if (set(requested) - {'cameraId', 'captureGeneration'} or any(len(v) != 1 for v in requested.values())
                        or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', requested.get('cameraId', [''])[0])
                        or 'captureGeneration' in requested and not re.fullmatch(r'[0-9a-f]{32}', requested['captureGeneration'][0])):
                    raise ValueError('Invalid encoded preview identity')
            suffix = ('?' + urllib.parse.urlencode({k:v[0] for k,v in requested.items()})) if requested else ''
            with urllib.request.urlopen('http://127.0.0.1:8091' + target + suffix, timeout=8 if target == '/live.mp4' else 4) as response:
                content_type = response.headers.get_content_type()
                expected = ('application/json' if target == '/stream-state' else
                            'video/x-matroska' if target == '/recording.mkv' else
                            'video/mp4' if target == '/live.mp4' else
                            'application/x-ccc-h264' if target == '/live.h264' else
                            'multipart/x-mixed-replace')
                if content_type != expected:
                    raise OSError('Unexpected native stream response')
                identity_headers = {}
                if target == '/live.h264':
                    identity = response.headers.get('X-Camera-Id', '')
                    generation = response.headers.get('X-Capture-Generation', '')
                    if (identity != requested['cameraId'][0] or not re.fullmatch(r'[0-9a-f]{32}', generation)
                            or 'captureGeneration' in requested and generation != requested['captureGeneration'][0]):
                        raise ValueError('Encoded preview source changed')
                    identity_headers = {'X-Camera-Id': identity, 'X-Capture-Generation': generation}
                if target == '/stream-state':
                    body = response.read(65537)
                    if len(body) > 65536:
                        raise ValueError('Oversized native video state')
                    state = json.loads(body)
                    if not isinstance(state, dict) or state.get('available') is not True:
                        raise ValueError('Native camera frames are unavailable')
                elif target == '/live.h264':
                    sequence, pts, keyframe, data = h264_wire.read_record(response)
                    h264_wire.validate_access_unit(data, keyframe, first=True)
                    body = h264_wire.encode_record(sequence, pts, keyframe, data)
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
                self.send_header('Content-Type', h264_wire.CONTENT_TYPE if target == '/live.h264' else expected + ('; boundary=frame' if target == '/stream.mjpg' else ''))
                for key, value in identity_headers.items(): self.send_header(key, value)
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
        except (OSError, ValueError, EOFError) as error:
            if not sent:
                self.send_bytes(503, 'application/json', b'{"error":"Native camera video unavailable; retry shortly"}')
            elif not isinstance(error, (BrokenPipeError, ConnectionResetError)):
                LOGGER.warning('Native %s proxy interrupted: %s', target, error)
        finally:
            if target != '/stream-state':
                self.close_connection = True

    handler.do_GET = native_get
