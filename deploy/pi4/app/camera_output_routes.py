"""Same-origin output settings and fixed UI assets; no remote-shell controls."""
import json
from urllib.parse import urlsplit
import urllib.request

import camera_catalog
import camera_output


def current():
    info = camera_catalog.choose()
    actual = {}
    try:
        with urllib.request.urlopen('http://127.0.0.1:8091/stream-state', timeout=2) as response:
            actual = json.loads(response.read(65536))
    except (OSError, ValueError):
        pass
    return camera_output.state(info, actual)


def install(handler, web):
    old_get, old_post = handler.do_GET, handler.do_POST

    def get(self):
        route = urlsplit(self.path).path
        if route in ('/camera_output.js', '/camera_output.css', '/preview_player.js', '/live_stream.js'):
            asset = web / route[1:]
            kind = 'text/javascript' if asset.suffix == '.js' else 'text/css'
            return self.send_bytes(200, kind + '; charset=utf-8', asset.read_bytes())
        if route != '/cameras/output':
            return old_get(self)
        try:
            return self.send_bytes(200, 'application/json', json.dumps(current()).encode())
        except Exception:
            return self.send_bytes(503, 'application/json', b'{"error":"Camera output settings are temporarily unavailable"}')

    def post(self):
        if urlsplit(self.path).path != '/cameras/output':
            return old_post(self)
        try:
            origin = urlsplit(self.headers.get('Origin', ''))
            if (origin.scheme not in ('http', 'https') or origin.netloc != self.headers.get('Host')
                    or self.headers.get('Sec-Fetch-Site') == 'cross-site'):
                return self.send_bytes(403, 'application/json', b'{"error":"Open these controls on the camera page"}')
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= 2048:
                return self.send_bytes(413, 'application/json', b'{"error":"Invalid settings request size"}')
            if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                raise ValueError('Expected JSON settings')
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict) or set(payload) != {'cameraId', 'width', 'height', 'fps'}:
                raise ValueError('Invalid output settings')
            info = camera_catalog.choose()
            if not info or payload.pop('cameraId') != info['id']:
                raise ValueError('The active camera changed. Reload the output settings.')
            camera_output.save(info, payload)
            return self.send_bytes(202, 'application/json', json.dumps(current()).encode())
        except (ValueError, TypeError, OverflowError) as error:
            return self.send_bytes(400, 'application/json', json.dumps({'error': str(error)}).encode())
        except Exception:
            return self.send_bytes(503, 'application/json', b'{"error":"Could not save camera output settings"}')

    handler.do_GET, handler.do_POST = get, post
