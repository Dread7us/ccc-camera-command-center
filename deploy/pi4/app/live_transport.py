"""Per-physical-camera live compression, fed only by existing preview owners.

Runs in the portal, not the camera process. One encoder/read connection per
camera is shared by viewers. Never changes camera output or archive encoding.
"""
import portal_origins
import json
import io
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.request
from PIL import Image

import camera_catalog
import live_preview
from native_video_routes import ORIGINS

CONFIG = Path('/var/lib/tcamera-hub/live-transport.json')
SETTINGS_LOCK = threading.RLock()
SOURCES_LOCK = threading.Lock()
SOURCES = {}
PREVIEW_PLANS = {}
PROBE = {'state': 'new', 'hardware': False, 'software': False}


def settings():
    try:
        value = json.loads(CONFIG.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def is_enabled(info):
    value = settings().get(info['id'])
    if isinstance(value, bool):
        return value
    # Preserve the deliberately enabled Pi3 installation; other inputs default off.
    return info.get('backend') != 'pixy' and live_preview.enabled()


def save(info, value):
    if not isinstance(value, bool):
        raise ValueError('H.264 enabled must be true or false')
    with SETTINGS_LOCK:
        data = settings(); data[info['id']] = value
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        if CONFIG.is_symlink():
            raise ValueError('Unsafe live settings file')
        fd, temporary = tempfile.mkstemp(prefix='.live-transport-', dir=CONFIG.parent)
        try:
            if os.name == 'posix': os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w') as stream:
                json.dump(data, stream); stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, CONFIG)
        finally:
            if os.path.exists(temporary): os.unlink(temporary)
    with SOURCES_LOCK:
        source = SOURCES.pop(info['id'], None)
    if source: source.close()


def probe():
    with SOURCES_LOCK:
        if PROBE['state'] != 'new': return
        PROBE['state'] = 'checking'
    def run():
        hardware = live_preview.hardware_available()
        software = live_preview.software_available()
        PROBE.update(hardware=hardware, software=software, state='ready')
    threading.Thread(target=run, daemon=True, name='live-transport-probe').start()


def camera(camera_id=''):
    if camera_id and not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', camera_id):
        raise ValueError('Invalid camera identity')
    catalog = camera_catalog.selection()
    selected = catalog.get('selected') or {}
    info = next((i for i in catalog.get('cameras', []) if i.get('id') == (camera_id or selected.get('id'))), None)
    if not info: raise ValueError('Camera is not connected')
    if info.get('backend') != 'pixy' and info['id'] != selected.get('id'):
        raise ValueError('Select this camera input before changing its live transport')
    return info


def plan(info):
    if info.get('backend') == 'pixy':
        # Pixy's existing owner updates its USB preview independently of CSI.
        # This is delivery cadence, not a sensor FPS setting.
        cached = PREVIEW_PLANS.get(info['id'])
        if cached and time.monotonic()-cached[0]<15: return dict(cached[1])
        with urllib.request.urlopen('http://127.0.0.1/monitor/preview.jpg?'+urlencode({'camera':info['id']}),timeout=3) as response:
            data = response.read(live_preview.MAX_BOX+1)
        if len(data)>live_preview.MAX_BOX: raise ValueError('Preview frame exceeds bound')
        with Image.open(io.BytesIO(data)) as image: width,height=image.size
        value = {'cameraId':info['id'], 'width':width, 'height':height, 'fps':2.0, 'targetFps':2.0}
        PREVIEW_PLANS[info['id']] = (time.monotonic(),value)
        return dict(value)
    with urllib.request.urlopen('http://127.0.0.1:8091/stream-state', timeout=2) as response:
        value = json.load(response)
    if value.get('cameraId') and value['cameraId'] != info['id']:
        raise ValueError('Camera source is switching; retry shortly')
    if not value.get('width') or not value.get('height'):
        raise ValueError('Waiting for fresh camera frames')
    return dict(value, cameraId=info['id'])


def encoder_for(value):
    if PROBE['hardware']:
        try:
            live_preview.command(value['width'], value['height'], max(.1, value['fps']))
            return 'h264_v4l2m2m'
        except ValueError: pass
    if PROBE['software']:
        live_preview.command(value['width'], value['height'], max(.1, value['fps']), 'libx264')
        return 'libx264'
    return ''


def native_encoded(value):
    preview = value.get('livePreview') if isinstance(value, dict) else None
    return (isinstance(preview, dict) and preview.get('version') == 2
            and preview.get('codec') == 'h264' and preview.get('container') == 'ccc-h264'
            and preview.get('path') == '/controls/live.h264'
            and preview.get('timestampUnit') == 'microseconds'
            and re.fullmatch(r'[0-9a-f]{32}', str(value.get('captureGeneration', ''))) is not None)


def describe(info):
    value = None; reason = ''; encoder = ''
    try:
        value = plan(info)
        if value.get('captureBackend') == 'picamera2-dual':
            encoder = 'native_h264' if native_encoded(value) else ''
            if not encoder: reason = 'Native preview unavailable; original JPEG view remains available'
        else:
            probe(); encoder = encoder_for(value)
            if not encoder: reason = 'Checking encoder support…' if PROBE['state'] != 'ready' else 'No supported encoder for this output'
    except (OSError, ValueError, KeyError) as error: reason = str(error)
    active = is_enabled(info)
    native = bool(value and value.get('captureBackend') == 'picamera2-dual')
    return {'cameraId':info['id'], 'enabled':active, 'available':bool(encoder),
            'checking':False if native else PROBE['state'] != 'ready', 'encoder':encoder,
            'encoderLabel':'Native hardware H.264 via CCC' if native and encoder else 'Hardware H.264' if encoder == 'h264_v4l2m2m' else 'CPU H.264' if encoder else '',
            'width':value.get('width') if value else None, 'height':value.get('height') if value else None,
            'sourceFps':value.get('fps') if value else None, 'reason':reason,
            'path':'' if native else '/controls/live.mp4?'+urlencode({'cameraId':info['id']}),
            'relayRequired':native,
            'note':'Live views only. Lossy compression; camera resolution, target FPS, photos and recordings are unchanged. Native MJPEG remains the fallback.'}


def advertise_catalog(catalog):
    """Advertise independent preview-only inputs without selecting the CSI camera."""
    for info in catalog.get('cameras',[]):
        info.pop('livePreview',None)
        if info.get('backend') != 'pixy' or not is_enabled(info): continue
        probe()
        options = describe(info)
        if options['available']:
            info['livePreview'] = {'version':1,'codec':'h264','container':'fragmented-mp4',
                'path':'/controls/live.mp4','width':options['width'],'height':options['height'],'fps':options['sourceFps']}
    return catalog


class Source:
    def __init__(self, info, value, encoder):
        self.info = info; self.plan = value; self.condition = threading.Condition()
        self.generation = str(time.monotonic_ns()); self.sequence = 0
        self.frame = None; self.seen = time.monotonic(); self.created = self.seen; self.closed = threading.Event()
        self.clients = threading.BoundedSemaphore(8); self.response = None; self.jpeg_clients = 0
        self.preview = live_preview.HardwarePreview(self, encoder, lambda:is_enabled(self.info) and not self.closed.is_set())
        self.preview.origins = ORIGINS
        self.preview.probed = self.preview.supported = True
        threading.Thread(target=self.read, daemon=True, name='live-owned-source').start()

    def state(self): return self.plan

    def publish(self, frame):
        if not 100 <= len(frame) <= live_preview.MAX_BOX or not frame.startswith(b'\xff\xd8') or not frame.endswith(b'\xff\xd9'): return
        with self.condition:
            self.frame = frame; self.sequence += 1; self.seen = time.monotonic(); self.condition.notify_all()

    def read(self):
        try:
            if self.info.get('backend') == 'pixy':
                while not self.closed.is_set():
                    with urllib.request.urlopen('http://127.0.0.1/monitor/preview.jpg?'+urlencode({'camera':self.info['id']}), timeout=3) as response:
                        self.publish(response.read(live_preview.MAX_BOX+1))
                    if self.idle() or self.closed.wait(.5): break
            else:
                with urllib.request.urlopen('http://127.0.0.1:8091/stream.mjpg', timeout=4) as response:
                    self.response = response; buffer = bytearray()
                    while not self.closed.is_set():
                        part = response.read1(65536)
                        if not part: break
                        buffer.extend(part)
                        if len(buffer) > live_preview.MAX_BOX: raise ValueError('Oversized camera frame')
                        while True:
                            start = buffer.find(b'\xff\xd8'); end = buffer.find(b'\xff\xd9', start+2) if start >= 0 else -1
                            if end < 0: break
                            self.publish(bytes(buffer[start:end+2])); del buffer[:end+2]
                        if self.idle(): break
        except (OSError, ValueError): pass
        finally: self.close()

    def idle(self):
        if self.jpeg_clients and is_enabled(self.info): return False
        job = self.preview.job
        return ((job and job['stop'].is_set()) or
                (not job and time.monotonic()-self.created > 8) or not is_enabled(self.info))

    def close(self):
        self.closed.set(); self.generation = 'closed'; self.preview.invalidate()
        # A socket read has a bounded timeout; do not block a settings save on it.
        with self.condition: self.frame = None; self.condition.notify_all()

    def serve_mjpeg(self, handler):
        if not self.clients.acquire(blocking=False):
            handler.send_error(503,'Preview capacity busy'); return
        self.jpeg_clients += 1
        try:
            handler.connection.settimeout(4); handler.send_response(200)
            handler.send_header('Content-Type','multipart/x-mixed-replace; boundary=frame')
            handler.send_header('Cache-Control','no-store'); handler.send_header('Connection','close')
            origin = handler.headers.get('Origin','')
            if (origin in ORIGINS or portal_origins.allowed(origin)): handler.send_header('Access-Control-Allow-Origin',origin)
            handler.end_headers(); previous = -1
            while not self.closed.is_set():
                with self.condition:
                    if not self.condition.wait_for(lambda:self.sequence != previous or self.closed.is_set(),4): break
                    if self.closed.is_set(): break
                    frame, previous = self.frame,self.sequence
                handler.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '+str(len(frame)).encode()+b'\r\n\r\n'+frame+b'\r\n');handler.wfile.flush()
        except OSError: pass
        finally:
            self.jpeg_clients -= 1; self.clients.release(); handler.close_connection = True


def source_for(info):
    value = plan(info)
    if value.get('captureBackend') == 'picamera2-dual':
        raise ValueError('Native H.264 uses the CCC relay; original JPEG remains available')
    encoder = encoder_for(value)
    if not is_enabled(info) or not encoder: raise ValueError('H.264 live transport is unavailable or off')
    with SOURCES_LOCK:
        for identity,old in list(SOURCES.items()):
            if old.closed.is_set(): SOURCES.pop(identity,None)
        source = SOURCES.get(info['id'])
        if source and (source.closed.is_set() or any(source.plan.get(k) != value.get(k) for k in ('width','height','targetFps'))):
            source.close(); source = None
        if source is None: source = SOURCES[info['id']] = Source(info, value, encoder)
    with source.condition:
        if not source.condition.wait_for(lambda:source.frame is not None or source.closed.is_set(),3) or source.closed.is_set():
            raise ValueError('Waiting for a fresh preview frame')
    return source


def install(handler, web):
    previous_get, previous_post = handler.do_GET, handler.do_POST
    def reply(request, data, code=200):
        return request.send_bytes(code,'application/json',json.dumps(data).encode())
    def get(request):
        parsed = urlsplit(request.path); query = parse_qs(parsed.query)
        if parsed.path in ('/live_transport.js','/live_transport_panel.js','/live_transport_player.js','/live_stream.js','/preview_player.js','/live_transport.css','/kiosk_power.js'):
            asset = web/parsed.path[1:]
            return request.send_bytes(200,'text/css' if asset.suffix == '.css' else 'text/javascript',asset.read_bytes())
        if parsed.path not in ('/controls/live-settings','/controls/live.mp4','/controls/live.mjpg','/controls/video-state'):
            return previous_get(request)
        try:
            info = camera(query.get('cameraId',[''])[0])
            if parsed.path == '/controls/live-settings': return reply(request, describe(info))
            if parsed.path == '/controls/video-state':
                value = plan(info)
                if value.get('captureBackend') == 'picamera2-dual':
                    if not is_enabled(info) or not native_encoded(value): value.pop('livePreview',None)
                    return reply(request,dict(value,available=True))
                value.pop('livePreview',None)
                options = describe(info)
                if options['enabled'] and options['available']:
                    value['livePreview'] = {'version':1,'codec':'h264','container':'fragmented-mp4','path':'/controls/live.mp4','sharedEncoder':True}
                return reply(request,dict(value,available=True))
            if parsed.path == '/controls/live.mjpg': return source_for(info).serve_mjpeg(request)
            return source_for(info).preview.serve(request)
        except (OSError, ValueError, KeyError) as error:
            return reply(request,{'error':str(error)[:180]},503)
    def post(request):
        if urlsplit(request.path).path != '/controls/live-settings': return previous_post(request)
        try:
            origin = urlsplit(request.headers.get('Origin',''))
            if origin.scheme not in ('http','https') or origin.netloc != request.headers.get('Host') or request.headers.get('Sec-Fetch-Site') == 'cross-site':
                return reply(request,{'error':'Open these controls on the camera page'},403)
            length = int(request.headers.get('Content-Length','0'))
            if not 1 <= length <= 1024 or request.headers.get('Content-Type','').split(';')[0] != 'application/json':
                raise ValueError('Expected small JSON settings')
            payload = json.loads(request.rfile.read(length))
            if not isinstance(payload,dict) or set(payload) != {'cameraId','enabled'}: raise ValueError('Invalid live settings')
            info = camera(payload['cameraId'])
            if payload['enabled'] is True and not describe(info)['available']: raise ValueError('Encoder is not ready for this camera output')
            save(info,payload['enabled'])
            return reply(request,describe(info))
        except (ValueError, TypeError, OSError) as error:
            return reply(request,{'error':str(error)[:180]},400)
    handler.do_GET, handler.do_POST = get, post
