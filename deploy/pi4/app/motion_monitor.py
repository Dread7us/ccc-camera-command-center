"""Opt-in, view-bound motion zones and foreground person confirmation.

Capture remains owned by the existing DVR recorder. This adapter only supplies
its motion decision; the Coral broker owns the sole TPU interpreter.
"""
import base64
import copy
from collections import deque
import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import re
import stat
import socket
import struct
import logging
import person_alerts
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from PIL import Image, ImageOps
import buffered_dvr
import media_orientation
import motion_zones


def number(value, minimum, maximum, name, integer=False):
    if (type(value) not in (int, float) or not minimum <= value <= maximum
            or not math.isfinite(value) or integer and int(value) != value):
        raise ValueError('Invalid ' + name)
    return int(value) if integer else float(value)


def normalize(value, camera_id):
    if not isinstance(value, dict) or set(value) - {'version', 'detector', 'personAlerts', 'preRollSeconds'}:
        raise ValueError('Invalid motion-zone settings')
    if type(value.get('version')) is not int or value.get('version') != 1:
        raise ValueError('Unsupported motion-zone settings')
    detector = motion_zones.normalize_policy(value.get('detector'), camera_id=camera_id)
    alerts = value.get('personAlerts', {})
    if (not isinstance(alerts, dict) or set(alerts) - {'enabled', 'confidence', 'confirmations', 'cooldownSeconds'}
            or type(alerts.get('enabled', False)) is not bool):
        raise ValueError('Invalid person alert settings')
    pre = number(value.get('preRollSeconds', 0), 0, 5, 'pre-recording seconds', True)
    detector['settleSeconds'] = max(detector['settleSeconds'], pre)
    return dict(version=1, detector=detector, preRollSeconds=pre,
                personAlerts=dict(enabled=alerts.get('enabled', False),
                    confidence=number(alerts.get('confidence', .65), .45, .99, 'person confidence'),
                    confirmations=number(alerts.get('confirmations', 2), 2, 5, 'person confirmations', True),
                    cooldownSeconds=number(alerts.get('cooldownSeconds', 60), 10, 3600, 'person alert cooldown', True)))


MAX_SETTINGS_BYTES = 1024 * 1024


def read_json(path):
    """Read one bounded regular state file without following a symlink/FIFO."""
    path = Path(path)
    if path.is_symlink():
        raise OSError('Unsafe motion settings path')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= MAX_SETTINGS_BYTES:
            raise OSError('Motion settings file is not a bounded regular file')
        with os.fdopen(os.dup(fd), 'rb') as source:
            data = source.read(MAX_SETTINGS_BYTES + 1)
        if len(data) > MAX_SETTINGS_BYTES:
            raise OSError('Motion settings file exceeds the storage limit')
        try:return json.loads(data)
        except RecursionError:raise ValueError('Motion settings are nested too deeply') from None
    finally:
        os.close(fd)


def atomic_json(path, value):
    """Replace only this state file; never truncate a reusable temporary path."""
    path = Path(path)
    data = json.dumps(value, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(data) > MAX_SETTINGS_BYTES:
        raise ValueError('Motion settings exceed the storage limit')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink() or path.exists() and not path.is_file():
        raise OSError('Unsafe motion settings path')
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    temp = Path(name)
    try:
        if hasattr(os, 'fchmod'):os.fchmod(fd, 0o640)
        else:os.chmod(temp, 0o640)
        with os.fdopen(fd, 'wb') as out:
            fd = None
            out.write(data); out.flush(); os.fsync(out.fileno())
        if path.is_symlink() or path.exists() and not path.is_file():
            raise OSError('Unsafe motion settings path')
        os.replace(temp, path)
        if os.name != 'nt':
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:os.fsync(directory)
            finally:os.close(directory)
    finally:
        if fd is not None:os.close(fd)
        if temp.exists():temp.unlink()


def oriented(body, profile, edge=1280):
    """Bounded diagnostic image; camera and recorded pixels are unchanged."""
    with Image.open(io.BytesIO(body)) as source:
        if source.width * source.height > 64 * 1024**2:
            raise ValueError('Unsupported camera image dimensions')
        if edge: source.draft('RGB', (edge, edge))
        image = ImageOps.exif_transpose(source).convert('RGB')
    if edge: image.thumbnail((edge, edge), Image.Resampling.BILINEAR)
    if profile['mirrorHorizontal']: image = ImageOps.mirror(image)
    if profile['mirrorVertical']: image = ImageOps.flip(image)
    angle = profile['cameraRotation']
    turns = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
    if angle in turns: image = image.transpose(turns[angle])
    elif angle: image = image.rotate(-angle, resample=Image.Resampling.BICUBIC, expand=True)
    return image


def send_confirming_frame(event, source, profile, address=Path('/var/lib/ccc-alerts/photo.sock')):
    """Relay takes only confirmed frames via its private local socket."""
    if not source or not hasattr(socket, 'SO_PEERCRED') or not address.is_socket():
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(.6)
        conn.connect(str(address))
        uid = struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
        if uid != address.parent.stat().st_uid or uid != address.stat().st_uid:
            return
        # Never transmit the classifier crop or EXIF data. Only encode on confirmation.
        image = oriented(source,profile,edge=None)
        buf = io.BytesIO()
        image.save(buf, 'JPEG', quality=95)
        data = buf.getvalue()
        if len(data) <= 4*1024**2:
            conn.sendall(event['id'].encode('ascii')+struct.pack('!I',len(data))+data)


def jpeg(image):
    output = io.BytesIO(); image.save(output, 'JPEG', quality=85); return output.getvalue()


def person_matches(detections, crop, zones):
    """Map crop coordinates to display coordinates, then require a zone center."""
    result = []
    x, y, w, h = crop
    for item in detections:
        if item.get('label') != 'person': continue
        box = item.get('boxNormalized')
        if (not isinstance(box, list) or len(box) != 4
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)
                or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1)
                or type(item.get('confidence')) not in (int, float)
                or not math.isfinite(item['confidence']) or not 0 <= item['confidence'] <= 1): continue
        full = [x + box[0]*w, y + box[1]*h, x + box[2]*w, y + box[3]*h]
        cx, cy = (full[0]+full[2])/2, (full[1]+full[3])/2
        for zone in zones:
            r = zone['rect']
            if r['x'] <= cx <= r['x']+r['width'] and r['y'] <= cy <= r['y']+r['height']:
                result.append(dict(zone=zone['id'], zoneName=zone['name'], box=full,
                                   confidence=float(item['confidence'])))
    return result


def same_person(a, b):
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0, right-left)*max(0, bottom-top)
    smaller = min((a[2]-a[0])*(a[3]-a[1]), (b[2]-b[0])*(b[3]-b[1]))
    return smaller > 0 and intersection / smaller >= .15


class Monitor:
    def __init__(self, namespace, start_worker=True, analyzer_factory=None):
        self.ns = namespace; self.base = Path(namespace['BASE'])
        self.path = self.base/'motion-zones.json'; self.events_path = self.base/'motion-zone-events.json'
        self.lock = threading.RLock(); self.policies = {}; self.detectors = {}; self.states = {}
        self.contexts = {}; self.cap_cache = {}; self.person_history = {}; self.notified = {}
        self.candidates = {}; self.pending = set(); self.jobs = queue.Queue(maxsize=8)
        self.events = deque(maxlen=100); self.analyzer_factory = analyzer_factory
        try:
            loaded = read_json(self.path)
            if not isinstance(loaded, dict) or len(loaded) > 64: raise ValueError()
            for camera, value in loaded.items():
                if not isinstance(camera, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', camera):raise ValueError('Invalid saved recording camera')
                self.policies[camera] = normalize(value, value['detector']['cameraId'])
        except FileNotFoundError: pass
        except (OSError, ValueError, KeyError, TypeError):
            self.load_error = 'Saved motion-zone settings need repair; motion decisions are paused to preserve the configured zone boundaries.'
        try:
            values = read_json(self.events_path)
            if isinstance(values, list):
                for e in values[-100:]:
                    if isinstance(e,dict) and person_alerts.ID.fullmatch(str(e.get('id',''))):
                        e['libraryUrl'] = '/recordings?alert='+e['id']+'&pageSize=24'
                self.events.extend(event for event in values[-100:] if isinstance(event, dict) and type(event.get('epoch')) in (int,float) and 0 <= event['epoch'] <= 10**12 and math.isfinite(event['epoch']))
        except (OSError, ValueError): pass
        if start_worker:
            threading.Thread(target=self.person_worker, name='coral-motion-zones', daemon=True).start()

    def camera(self, camera):
        if not isinstance(camera, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', camera):
            raise ValueError('Choose a known recording camera')
        item = self.ns['recorder_catalog']().get(camera)
        if not item: raise ValueError('Camera recording controls are unavailable')
        return item

    def context(self, camera, orientation=None, fresh=False):
        now = time.monotonic()
        with self.lock:
            cached = self.contexts.get(camera)
            if not fresh and cached and now-cached[0] < .3:
                # A capture-time orientation change must invalidate the pose
                # cache immediately, even inside its short polling interval.
                if orientation is None or media_orientation.normalize(orientation) == cached[1]['profile']:
                    return cached[1]
        self.camera(camera)
        page = next((p for p in self.ns['_camera_page_snapshot']()
                     if p.get('recorderId') == camera and p.get('selected') and p.get('connected')), None)
        if not page: raise OSError('Selected camera is unavailable; zones are paused')
        profile = media_orientation.normalize(orientation or self.ns['capture_orientation'](page['node'], page['cameraId']), page['cameraId'])
        pan = tilt = None
        if page.get('capabilities', {}).get('panTilt'):
            node = self.ns['discovery_nodes']().get(page['node'])
            if not node: raise OSError('Camera movement state is unavailable')
            _, state = self.ns['node_request_json'](node, '/controls/state?cameraId='+page['cameraId'], timeout=1.5)
            if state.get('cameraId') != page['cameraId'] or state.get('connected') is not True:
                raise OSError('Camera movement state changed; zones are paused')
            pan, tilt = state.get('pan'), state.get('tilt')
            if type(pan) is not int or type(tilt) is not int or not 0 <= pan <= 1000 or not 0 <= tilt <= 1000: raise OSError('Camera position is unavailable')
        view = dict(cameraId=page['cameraId'], pan=pan, tilt=tilt, orientationKey=media_orientation.signature(profile))
        view['key'] = hashlib.sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()
        value = dict(view=view, profile=profile)
        with self.lock: self.contexts[camera] = (now, value)
        return value

    def capabilities(self, camera, fresh=False):
        now = time.monotonic()
        with self.lock:
            cached = self.cap_cache.get(camera)
            if not fresh and cached and now-cached[0] < 20: return cached[1]
        result = dict(preRollAvailable=False, maxPreRollSeconds=0)
        source = buffered_dvr.source(self.ns['CFG'], camera)
        if source:
            try:
                value = buffered_dvr.request(source['url'], '/capabilities').get('preRoll', {})
                if value.get('available') is True and value.get('originalPackets') is True:
                    result = dict(preRollAvailable=True, maxPreRollSeconds=min(5, int(value['maxSeconds'])))
            except (ValueError, OSError, KeyError, TypeError): pass
        with self.lock: self.cap_cache[camera] = (now, result)
        return result

    def enabled(self, camera):
        with self.lock: return bool(getattr(self, 'load_error', '') or self.policies.get(camera, {}).get('detector', {}).get('enabled'))

    def pre_roll(self, camera):
        with self.lock:
            value = self.policies.get(camera, {})
            return value.get('preRollSeconds', 0) if value.get('detector', {}).get('enabled') else 0

    def get(self, camera):
        self.camera(camera)
        with self.lock:
            settings = self.policies.get(camera); status = dict(self.states.get(camera, {}))
        if settings is None:
            try: identity = self.context(camera)['view']['cameraId']
            except OSError: identity = ''
            settings = normalize(dict(version=1, detector=dict(cameraId=identity), preRollSeconds=0), identity or None)
        if getattr(self, 'load_error', ''): status['error'] = self.load_error
        return dict(camera=camera, settings=copy.deepcopy(settings), status=copy.deepcopy(status), capabilities=copy.deepcopy(self.capabilities(camera)))

    def scene(self, camera):
        item = self.camera(camera); context = self.context(camera, fresh=True)
        image = oriented(self.ns['fetch_jpeg'](item['stillUrl']), context['profile'])
        # Fencing after the fetch prevents drawing on a view which moved mid-request.
        after = self.context(camera, fresh=True)
        if after['view']['key'] != context['view']['key']: raise OSError('Camera moved; refresh the zone image')
        return dict(image='data:image/jpeg;base64,'+base64.b64encode(jpeg(image)).decode(),
                    width=image.width, height=image.height, view=copy.deepcopy(context['view']), capabilities=copy.deepcopy(self.capabilities(camera)))

    def save(self, camera, settings, view_key):
        if getattr(self, 'load_error', ''): raise OSError(self.load_error)
        self.camera(camera); context = self.context(camera, fresh=True); view = context['view']
        if not isinstance(view_key, str) or view_key != view['key']:
            raise ValueError('The camera view changed. Refresh its image before saving zones.')
        value = normalize(settings, view['cameraId'])
        if value['preRollSeconds']:
            cap = self.capabilities(camera, fresh=True)
            if not cap['preRollAvailable'] or value['preRollSeconds'] > cap['maxPreRollSeconds']:
                raise ValueError('Pre-recording is unavailable on this camera; choose zero seconds')
        # Capability checks may wait on another device. Bind only a view that
        # still matches the image the user reviewed after those checks finish.
        if self.context(camera, fresh=True)['view']['key'] != view_key:
            raise ValueError('The camera view changed. Refresh its image before saving zones.')
        value['detector']['viewBinding'] = dict(positionId='', pan=view['pan'], tilt=view['tilt'], orientationKey=view['orientationKey'])
        with self.lock:
            updated = dict(self.policies); updated[camera] = value
            if len(updated) > 64: raise ValueError('Too many camera policies')
            atomic_json(self.path, updated); self.policies = updated; self.load_error = ''
            self.detectors.pop(camera, None); self.person_history.pop(camera, None); self.candidates.pop(camera, None)
            self.states[camera] = dict(ready=False, reason='Saved · establishing a fresh motion baseline', updatedEpoch=time.time())
        return self.get(camera)

    def evaluate(self, camera, item, body, orientation, epoch):
        if getattr(self, 'load_error', ''):
            return dict(triggered=False, changedPercent=0, ready=False, reason=self.load_error)
        with self.lock: settings = self.policies.get(camera)
        if not settings or not settings['detector']['enabled']: return None
        try:
            context = self.context(camera, orientation); view = context['view']; policy = settings['detector']; binding = policy['viewBinding']
            matches = (view['cameraId'] == policy['cameraId'] and view['orientationKey'] == binding['orientationKey']
                       and all(binding[k] is None and view[k] is None or type(binding[k]) is int and type(view[k]) is int and abs(binding[k]-view[k]) <= 3 for k in ('pan', 'tilt')))
            with self.lock:
                detector = self.detectors.setdefault(camera, motion_zones.Detector(policy)); detector.reconfigure(policy)
            if not matches:
                detector.reset(); raise OSError('Paused · camera is looking away from the saved zone view')
            image = oriented(body, context['profile']); gray = image.convert('L'); gray.thumbnail((320, 180), Image.Resampling.BILINEAR)
            result = detector.process(bytes(gray.getdata()), gray.width, gray.height, time.monotonic(), viewKey=view['key'])
            result.update(updatedEpoch=epoch, viewKey=view['key'])
            with self.lock:
                if self.policies.get(camera) is not settings or self.detectors.get(camera) is not detector:
                    return dict(triggered=False, changedPercent=0, ready=False, reason='Motion settings changed; establishing a new baseline')
                self.states[camera] = {**self.states.get(camera, {}), **result}
                if result['triggered']:
                    self.states[camera].update(lastMotionEpoch=epoch, lastMotionZones=result['triggeredZones'])
                    self.candidates[camera] = (time.monotonic()+8, result['triggeredZones'])
                candidate = self.candidates.get(camera)
            if candidate and candidate[0] >= time.monotonic() and settings['personAlerts']['enabled'] and result['ready']:
                zones = [z for z in policy['zones'] if z['id'] in candidate[1] and z['enabled']]
                self.enqueue(camera, settings, view, image, zones, epoch, body, context['profile'], result['triggered'])
            return result
        except (ValueError, OSError, KeyError) as error:
            with self.lock:
                if camera in self.detectors: self.detectors[camera].reset()
                self.states[camera] = dict(ready=False, reason=str(error)[:200], updatedEpoch=epoch, triggered=False)
                self.person_history.pop(camera, None); self.candidates.pop(camera, None)
            return dict(triggered=False, changedPercent=0, ready=False, reason=str(error)[:200])

    def enqueue(self, camera, settings, view, image, zones, epoch, source=None, profile=None, triggered=False):
        if not zones: return
        with self.lock:
            if camera in self.pending: return
            last = self.states.get(camera, {}).get('lastPersonCheckEpoch', 0)
            if epoch-last < .5 or epoch < self.states.get(camera, {}).get('personRetryAfter', 0): return
            self.pending.add(camera)
        try:
            x = max(0, min(z['rect']['x'] for z in zones)-.04); y = max(0, min(z['rect']['y'] for z in zones)-.04)
            right = min(1, max(z['rect']['x']+z['rect']['width'] for z in zones)+.04)
            bottom = min(1, max(z['rect']['y']+z['rect']['height'] for z in zones)+.04)
            # Wide ground zones can cut off a nearby person's upper body.
            # Give Coral the whole scene for context. person_matches still
            # requires the box center inside the original triggered zone.
            if len(zones) == 1 and right-x >= .90 and bottom-y >= .50:
                x = y = 0
                right = bottom = 1
            cropped = image.crop((int(x*image.width), int(y*image.height), math.ceil(right*image.width), math.ceil(bottom*image.height)))
            # Map using the exact integer crop boundaries, not rounded UI geometry.
            left, top = int(x*image.width), int(y*image.height)
            crop = (left/image.width, top/image.height, cropped.width/image.width, cropped.height/image.height)
            cropped.thumbnail((960, 960), Image.Resampling.BILINEAR); data = jpeg(cropped)
            if len(data) > 2*1024**2: raise ValueError('Zone image exceeds the confirmation limit')
            self.jobs.put_nowait(dict(camera=camera, settings=settings, view=view, zones=zones, crop=crop, body=data,
                                     source=source, profile=profile, triggered=triggered,
                                     frameHash=hashlib.sha256(data).hexdigest(), epoch=epoch, queued=time.monotonic()))
        except (ValueError, queue.Full):
            with self.lock: self.pending.discard(camera)

    def person_worker(self):
        while True:
            job = self.jobs.get(); camera = job['camera']
            try:
                if time.monotonic()-job['queued'] > 3:
                    with self.lock: self.states.setdefault(camera, {}).update(personCheckError='Person check expired while waiting; motion recording remains active')
                    continue
                if self.context(camera, fresh=True)['view']['key'] != job['view']['key']: continue
                with self.lock:
                    if self.policies.get(camera) is not job['settings']: continue
                if self.analyzer_factory: analyzer = self.analyzer_factory(camera, job['settings']['personAlerts']['confidence'])
                else:
                    import coral_remote
                    analyzer = coral_remote.RemoteAnalyzer(dict(transport='unix', socket=coral_remote.SOCKET,
                        sourceId='motion-'+hashlib.sha256(camera.encode()).hexdigest()[:20]), threshold=job['settings']['personAlerts']['confidence'])
                result = analyzer.analyze_bytes(job['body'])
                if time.monotonic()-job['queued'] > 5:
                    with self.lock: self.states.setdefault(camera, {}).update(personCheckError='Person confirmation took too long; motion recording remains active')
                    continue
                # A camera moved or a policy edited during inference cannot create a stale alert.
                if self.context(camera, fresh=True)['view']['key'] != job['view']['key']: continue
                matches = person_matches(result.get('detections', []), job['crop'], job['zones'])
                self.confirm(job, matches)
                with self.lock:
                    if self.policies.get(camera) is job['settings']:
                        self.states.setdefault(camera, {}).update(lastPersonCheckEpoch=job['epoch'], personCheckError='')
            except Exception as error:
                with self.lock:
                    self.person_history.pop(camera, None)
                    self.states.setdefault(camera, {}).update(personCheckError='Person confirmation unavailable · '+str(error)[:130], personRetryAfter=time.time()+5)
            finally:
                with self.lock: self.pending.discard(camera)
                self.jobs.task_done()

    def confirm(self, job, matches):
        emitted = []
        camera, epoch = job['camera'], job['epoch']; alerts = job['settings']['personAlerts']
        with self.lock:
            if self.policies.get(camera) is not job['settings']: return
            history = self.person_history.get(camera, {}); fresh = {}
            for item in matches:
                score = item.get('confidence')
                if type(score) not in (int, float) or not math.isfinite(score) or not alerts['confidence'] <= score <= 1: continue
                previous = history.get(item['zone']); count = 1
                if previous and previous.get('frameHash') == job.get('frameHash'):
                    fresh[item['zone']] = previous; continue
                if previous and 0 < epoch-previous['epoch'] <= 3 and same_person(previous['box'], item['box']): count = previous['count']+1
                moments = (previous['moments'] if count>1 else [])[-4:]+[epoch]
                current = dict(item, moments=moments, count=count, epoch=epoch, frameHash=job.get('frameHash'))
                if fresh.get(item['zone'], {}).get('count', 0) >= count: continue
                fresh[item['zone']] = current
                key = (camera, item['zone'])
                if count < alerts['confirmations'] or epoch-self.notified.get(key, 0) < alerts['cooldownSeconds']: continue
                record = self.ns['RECORDING_STATE'].get(camera, {})
                name = record.get('motionVideoFile', '') if record.get('motionVideoCaptureStartedEpoch', 0) >= epoch-15 else ''
                event_id = hashlib.sha256((camera+item['zone']+str(epoch)).encode()).hexdigest()[:24]
                url = '/recordings?'+urlencode({'alert':event_id, 'pageSize':24})
                event = dict(id=event_id, epoch=epoch, confirmedEpochs=moments,
                    camera=camera, kind='person', zoneName=item['zoneName'], confidence=item['confidence'],
                    title='Person near '+item['zoneName'], message='Confirmed across '+str(count)+' frames', recordingName=name, libraryUrl=url)
                if job.get('source'):
                    event['photoSha'] = hashlib.sha256(job['source']).hexdigest()
                updated_events = [event, *list(self.events)][:100]
                atomic_json(self.events_path, updated_events)
                emitted.append(event)
                self.events = deque(updated_events, maxlen=100); self.notified[key] = epoch
                self.states.setdefault(camera, {}).update(lastAlertEpoch=epoch, lastAlert=event['title'])
            self.person_history[camera] = fresh
        # No network, image conversion or catalog access under the detector lock.
        if emitted:
            for event in emitted:
                try:
                    send_confirming_frame(event,job.get('source'),job.get('profile'))
                except Exception:
                    logging.warning('Alert photo unavailable. Text notification still enabled.')
            person_alerts.register(self.ns,emitted)
            try:
                if (job.get('source') and not job.get('triggered') and
                    self.ns.get('RECORDING_POLICY',{}).get(camera,{}).get('motionStills') and
                    self.ns['_capture_space_available'](self.ns['CFG']['photos']) is True):
                    self.ns['write_dvr_still'](camera,dict(orientation=job['profile']),job['source'],'motion-alert')
            except Exception:
                logging.exception('Could not save confirmed motion still')


_instances = {}; _guard = threading.Lock()


def manager(namespace):
    key = id(namespace)
    with _guard:
        if key not in _instances: _instances[key] = Monitor(namespace)
        return _instances[key]


def enabled(namespace, camera): return manager(namespace).enabled(camera)
def pre_roll(namespace, camera): return manager(namespace).pre_roll(camera)
def evaluate(namespace, camera, item, body, orientation, epoch):
    return manager(namespace).evaluate(camera, item, body, orientation, epoch)


def bind(handler, namespace):
    previous_get, previous_post = handler.do_GET, handler.do_POST

    def get(request):
        parsed = urlsplit(request.path)
        if parsed.path not in ('/motion-zones', '/motion-zones/scene', '/motion-zones/events'): return previous_get(request)
        try:
            service = manager(namespace); query = parse_qs(parsed.query)
            if parsed.path.endswith('/events'):
                after = float(query.get('after', ['0'])[0]); number(after, 0, 10**12, 'event cursor')
                with service.lock: result = copy.deepcopy(dict(events=[e for e in service.events if e.get('epoch', 0) > after], status=service.states))
            else:
                camera = query.get('camera', [''])[0]
                result = service.scene(camera) if parsed.path.endswith('/scene') else service.get(camera)
            return request.json(result)
        except (ValueError, TypeError) as error: return request.json({'error':str(error)}, 400)
        except Exception as error: return request.json({'error':str(error)[:200]}, 503)

    def post(request):
        if urlsplit(request.path).path != '/motion-zones': return previous_post(request)
        if not namespace['_same_site_json_request'](request.headers) or request.headers.get('Sec-Fetch-Site') == 'cross-site':
            return request.json({'error':'Open motion settings from CCC'}, 403)
        try:
            length = int(request.headers.get('Content-Length', '0'))
            if request.headers.get('Content-Type', '').split(';')[0] != 'application/json' or not 1 <= length <= 65536:
                raise ValueError('Expected a small JSON settings request')
            data = json.loads(request.rfile.read(length))
            if not isinstance(data, dict) or set(data) != {'camera', 'settings', 'viewKey'}: raise ValueError('Invalid motion settings request')
            return request.json(manager(namespace).save(data['camera'], data['settings'], data['viewKey']))
        except (ValueError, TypeError, KeyError) as error: return request.json({'error':str(error)}, 400)
        except Exception as error: return request.json({'error':str(error)[:200]}, 503)
    handler.do_GET, handler.do_POST = get, post
