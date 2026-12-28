"""Read-only, discovered-camera microphone capability for the CCC overview.

The audio itself stays on the camera host's existing shared MP3 broadcaster.
This adapter never starts capture, records audio, changes settings or proxies
untrusted URLs. Browser audio elements do not need CORS for ordinary playback.
"""
import re
import threading
import time
import urllib.parse


class AudioStatus:
    def __init__(self, namespace, clock=time.monotonic, epoch=time.time):
        self.ns = namespace
        self.clock = clock
        self.epoch = epoch
        self.lock = threading.Lock()
        self.entries = {}
        self.host_locks = {}

    def _host_status(self, node_id, node):
        # Include the current trusted candidate set so address/fallback changes
        # do not inherit another interface's stale result. Coalesce per host,
        # rather than holding a global lock while a missing API times out.
        key = (node_id, tuple(self.ns['node_candidate_urls'](node)))
        with self.lock:
            host_lock = self.host_locks.setdefault(key, threading.Lock())
        with host_lock:
            cached = self.entries.get(key)
            if cached and self.clock() < cached['expires']:
                return cached['value']
            try:
                base, raw = self.ns['node_request_json'](node, '/audio/status', timeout=1.5)
                value = (base, raw if isinstance(raw, dict) else {})
            except Exception:
                value = ('', {})
            # Short positive cache discovers unplugging promptly; a missing
            # older API gets a brief cooldown instead of a timeout per card.
            ttl = 2.0 if value[1].get('available') is True else 8.0
            self.entries[key] = {'expires': self.clock() + ttl, 'value': value}
            return value

    @staticmethod
    def _belongs_to_camera(raw, page, camera_id):
        if 'cameraId' in raw:
            return raw.get('cameraId') == camera_id
        if 'cameraIds' in raw:
            values = raw.get('cameraIds')
            return isinstance(values, list) and camera_id in values
        # Existing camera hosts expose one ambient USB microphone for their
        # selected capture camera. Do not duplicate it onto Pixy or inactive
        # cameras just because they share that computer's network address.
        return page.get('selected') is True and page.get('previewOnly') is not True

    def snapshot(self, node_id, camera_id):
        node, page = self.ns['_camera_control_target'](node_id, camera_id)
        result = {'node': node_id, 'cameraId': camera_id,
                  'available': False, 'checkedEpoch': self.epoch()}
        base, raw = self._host_status(node_id, node)
        if (raw.get('available') is not True
                or not self._belongs_to_camera(raw, page, camera_id)):
            return result
        # Only the successful, administratively discovered node supplies the
        # origin. Ignore any stream URL a response document may contain.
        public = self.ns['_browser_camera_base'](node, base, {})
        parsed = urllib.parse.urlsplit(public)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ('', '/')):
            return result
        try:
            parsed.port  # Validate malformed ports before exposing the URL.
        except ValueError:
            return result
        selected = raw.get('selected') if isinstance(raw.get('selected'), dict) else {}
        identity = selected.get('id', '')
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', identity):
            identity = 'microphone'
        label = ' '.join(str(selected.get('label') or 'Camera microphone').replace('\x00', ' ').split())[:160]
        result.update(available=True, streamUrl=public.rstrip('/') + '/audio/live.mp3',
                      sourceId=node_id + ':' + identity, microphoneId=identity,
                      microphoneLabel=label, codec='mp3')
        # The broadcaster remembers its last capture error until subscribe()
        # retries it. A reconnected, detected microphone must still offer the
        # user an unmute/retry action rather than becoming permanently hidden.
        if isinstance(raw.get('error'), str) and raw['error'].strip():
            result['streamError'] = ' '.join(raw['error'].replace('\x00', ' ').split())[:160]
        return result


def bind(handler, namespace):
    previous_get = handler.do_GET
    audio = AudioStatus(namespace)

    def get(request):
        parsed = urllib.parse.urlsplit(request.path)
        prefix = namespace['CFG'].get('publicPath', '')
        path = parsed.path[len(prefix):] if prefix and parsed.path.startswith(prefix + '/') else parsed.path
        if path != '/discovery/audio-status':
            return previous_get(request)
        if not namespace['CFG'].get('central'):
            return request.json({'error': 'Camera audio discovery is hosted centrally'}, 404)
        query = urllib.parse.parse_qs(parsed.query)
        node_id = query.get('node', [''])[0]
        camera_id = query.get('cameraId', [''])[0]
        try:
            return request.json(audio.snapshot(node_id, camera_id))
        except ValueError:
            return request.json({'node': node_id, 'cameraId': camera_id, 'available': False,
                                 'checkedEpoch': audio.epoch()})
        except Exception:
            return request.json({'node': node_id, 'cameraId': camera_id, 'available': False,
                                 'checkedEpoch': audio.epoch()})

    handler.do_GET = get
    return audio
