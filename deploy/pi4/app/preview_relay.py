"""Read-only, byte-preserving preview fanout on the coordinator.

Only enrolled discovery identities select fixed camera routes. No encoder,
camera handle, recording API or user-provided upstream URL is used here.
"""
from collections import deque
import http.client
import ipaddress
import json
import math
import re
import socket
import threading
import time
from urllib.parse import urlsplit, urlencode, parse_qs

MAX_FRAME = 16 * 1024 * 1024
MAX_INIT = 1024 * 1024
MAX_CLIENTS = 12
IDLE_SECONDS = 5
IDENTITY = re.compile(r'[A-Za-z0-9_.:-]{1,160}\Z')
import os
PI4_CAMERA = os.environ.get('CCC_PREVIEW_CAMERA_ID', '')
GENERATION = re.compile(r'[0-9a-f]{32}\Z')


def private_origin(value):
    if not isinstance(value,str): raise ValueError('Invalid discovered camera origin')
    p = urlsplit(value)
    if (p.scheme != 'http' or not p.hostname or p.username or p.password
            or p.path not in ('', '/') or p.query or p.fragment
            or not (ipaddress.ip_address(p.hostname).is_private
                    or ipaddress.ip_address(p.hostname).is_loopback)):
        raise ValueError('Invalid discovered camera origin')
    return value.rstrip('/')


def open_http(origin, path, timeout=3):
    p = urlsplit(private_origin(origin))
    connection = http.client.HTTPConnection(p.hostname, p.port, timeout=timeout)
    try:
        connection.request('GET', path, headers={'Connection': 'close'})
        response = connection.getresponse()
        if response.status != 200:
            raise OSError('Preview source unavailable')
        return connection, response
    except Exception:
        connection.close()
        raise


def read_json(origin, path):
    connection, response = open_http(origin, path)
    try:
        if response.getheader('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('Unexpected discovery response')
        body = response.read(MAX_INIT + 1)
        if len(body) > MAX_INIT:
            raise ValueError('Discovery response exceeds bound')
        return json.loads(body)
    finally:
        connection.close()


class Resolver:
    def __init__(self, backend, fetch=read_json, clock=time.monotonic, allow_native=False):
        self.backend = private_origin(backend)
        self.fetch, self.clock = fetch, clock
        self.lock = threading.Lock()
        self.pages, self.expires, self.generation = [], 0, 0
        self.allow_native = allow_native is True

    def confirm(self, target):
        with self.lock:
            if target.get('catalogGeneration') != self.generation:
                raise ValueError('Camera discovery changed; retry the current address')

    def resolve(self, node, camera_id, codec):
        if (not IDENTITY.fullmatch(node) or not IDENTITY.fullmatch(camera_id)
                or codec not in ('mp4', 'mjpeg')):
            raise ValueError('Invalid preview identity')
        with self.lock:
            if self.clock() >= self.expires:
                data = self.fetch(self.backend, '/discovery?rescan=0')
                if not isinstance(data,dict): raise ValueError('Invalid discovered camera list')
                pages = data.get('pages')
                if not isinstance(pages, list) or len(pages) > 256 or not all(isinstance(p,dict) for p in pages):
                    raise ValueError('Invalid discovered camera list')
                self.pages, self.expires = pages, self.clock() + 2
                self.generation += 1
            generation = self.generation
            page = next((p for p in self.pages if p.get('node') == node
                         and p.get('cameraId') == camera_id), None)
        if (not page or page.get('connected') is not True
                or page.get('selected') is not True or page.get('previewOnly') is True):
            raise ValueError('Selected camera preview is unavailable')
        origin = private_origin(page.get('url', ''))
        state = None
        candidate = (codec == 'mp4' and self.allow_native and node == 'local'
                     and bool(PI4_CAMERA) and camera_id == PI4_CAMERA and page.get('recorderId') == 'pi4')
        if candidate:
            state = self.fetch(origin, '/controls/video-state?'+urlencode({'cameraId': camera_id}))
        native = (candidate and isinstance(state,dict) and isinstance(state.get('livePreview'),dict)
                  and state['livePreview'].get('version') == 2)
        field, path = (('liveH264Url', '/controls/live.h264') if native else
                       ('liveVideoUrl', '/controls/live.mp4') if codec == 'mp4' else
                       ('liveStreamUrl', '/controls/stream.mjpg'))
        advertised_value = page.get(field, origin + path if native else None)
        if not isinstance(advertised_value,str): raise ValueError('Invalid advertised preview')
        advertised = urlsplit(advertised_value)
        if (private_origin(advertised.scheme + '://' + advertised.netloc) != origin
                or advertised.path != path or advertised.query or advertised.fragment):
            raise ValueError('This camera does not advertise the requested preview')
        if codec == 'mp4' and not native and page.get('liveVideoCodec') != 'h264':
            raise ValueError('H.264 preview is not enabled')
        if state is None:
            state = self.fetch(origin, '/controls/video-state?'+urlencode({'cameraId': camera_id}))
        if not isinstance(state,dict) or state.get('available') is not True or state.get('cameraId') != camera_id:
            raise ValueError('Camera source changed')
        signature = (origin, camera_id, state.get('width'), state.get('height'), state.get('targetFps'))
        target = {'key': (node, camera_id), 'signature': signature, 'origin': origin,
                  'path': path+'?'+urlencode({'cameraId': camera_id}), 'codec': codec,
                  'catalogGeneration':generation}
        if native:
            preview = state.get('livePreview', {})
            capture_generation = state.get('captureGeneration')
            width, height = state.get('width'), state.get('height')
            if (not isinstance(preview, dict) or preview.get('version') != 2
                    or preview.get('codec') != 'h264' or preview.get('container') != 'ccc-h264'
                    or preview.get('path') != path or preview.get('timestampUnit') != 'microseconds'
                    or preview.get('sharedEncoder') is not True
                    or not isinstance(capture_generation, str) or not GENERATION.fullmatch(capture_generation)
                    or page.get('liveH264Generation', capture_generation) != capture_generation
                    or type(width) is not int or type(height) is not int
                    or not 16 <= width <= 8192 or not 16 <= height <= 8192
                    or width % 2 or height % 2 or width * height > 16777216
                    or preview.get('width') != width or preview.get('height') != height
                    or type(state.get('fps')) not in (int, float)
                    or not math.isfinite(state['fps']) or not 0 < state['fps'] <= 240):
                raise ValueError('Invalid timestamped native preview capability')
            target.update(transport='ccc-h264', captureGeneration=capture_generation,
                          width=width, height=height)
            target['path'] = path+'?'+urlencode({'cameraId':camera_id,'captureGeneration':capture_generation})
            target['signature'] += ('ccc-h264', capture_generation)
        self.confirm(target)
        return target


def boxes(data):
    at = 0
    while at < len(data):
        if len(data)-at < 8:
            raise ValueError('Truncated MP4 box')
        size = int.from_bytes(data[at:at+4], 'big')
        if size < 8 or size > MAX_FRAME or at+size > len(data):
            raise ValueError('Invalid MP4 box')
        yield data[at+4:at+8], data[at+8:at+size]
        at += size


def fragment_info(moof, defaults, media_size=None, default_sizes=None):
    """Require explicit independently-decodable fragment starts, not guesses."""
    trafs = [data for kind, data in boxes(moof[8:]) if kind == b'traf']
    if len(trafs) != 1:
        raise ValueError('Expected one video track')
    entries = list(boxes(trafs[0]))
    tfhd = next((data for kind, data in entries if kind == b'tfhd'), b'')
    if len(tfhd) < 8:
        raise ValueError('Missing fragment track')
    flags = int.from_bytes(tfhd[1:4], 'big')
    # MSE permits implicit moof-relative addressing for a single traf too.
    # In both forms its first trun must supply a relative data offset.
    if flags & 1:
        raise ValueError('Fragment must use relative offsets')
    track = int.from_bytes(tfhd[4:8], 'big')
    at = 8
    for bit in (2, 8):
        if flags & bit: at += 4
    default_size = (default_sizes or {}).get(track, 0)
    if flags & 16:
        if len(tfhd) < at+4: raise ValueError('Truncated sample size')
        default_size = int.from_bytes(tfhd[at:at+4], 'big'); at += 4
    if len(tfhd) < at: raise ValueError('Truncated track header')
    default = defaults.get(track)
    if flags & 32:
        if len(tfhd) < at+4: raise ValueError('Truncated sample flags')
        default = int.from_bytes(tfhd[at:at+4], 'big')
    count, first_flags, next_data = 0, None, None
    media_start = len(moof)+8
    media_end = media_start+media_size if media_size is not None else MAX_FRAME
    for kind, data in entries:
        if kind != b'trun': continue
        if len(data) < 8: raise ValueError('Truncated sample table')
        f = int.from_bytes(data[1:4], 'big')
        if f & 4 and f & 0x400: raise ValueError('Conflicting sample flags')
        n = int.from_bytes(data[4:8], 'big')
        if not 1 <= n <= 10000 or count+n > 10000: raise ValueError('Invalid sample count')
        if not count and not f & 1: raise ValueError('First video run needs a relative data offset')
        if f & 1:
            if len(data) < 12: raise ValueError('Truncated data offset')
            offset = int.from_bytes(data[8:12], 'big', signed=True)
            if offset < media_start or offset > media_end or next_data is not None and offset < next_data:
                raise ValueError('Video run points outside its media data')
            next_data = offset
        at = 8 + (4 if f & 1 else 0)
        sample_flags = default
        if f & 4:
            if len(data) < at+4: raise ValueError('Truncated first sample')
            sample_flags = int.from_bytes(data[at:at+4], 'big'); at += 4
        stride = sum(4 for bit in (0x100, 0x200, 0x400, 0x800) if f & bit)
        if len(data) != at+n*stride: raise ValueError('Invalid sample table length')
        if not count:
            if f & 0x400 and not f & 4:
                offset = at + (4 if f & 0x100 else 0) + (4 if f & 0x200 else 0)
                sample_flags = int.from_bytes(data[offset:offset+4], 'big')
            first_flags = sample_flags
        size_offset = (4 if f & 0x100 else 0)
        for sample in range(n):
            pos = at+sample*stride+size_offset
            size = int.from_bytes(data[pos:pos+4], 'big') if f & 0x200 else default_size
            if media_size is not None and size <= 0: raise ValueError('Missing video sample size')
            next_data += size
            if next_data > media_end: raise ValueError('Video samples exceed media data')
        count += n
    if not count or first_flags is None: raise ValueError('Missing video samples')
    # GStreamer leaves sample_depends_on unspecified (0) while declaring
    # non_sync_sample=0; FFmpeg explicitly uses depends_on=2. Both are valid.
    sync = not first_flags & 0x10000 and ((first_flags >> 24) & 3) in (0, 2)
    return sync, count


class Mp4Parser:
    def __init__(self, emit):
        self.emit, self.buffer = emit, bytearray()
        self.initial, self.fragment, self.defaults, self.default_sizes = b'', None, {}, {}
        self.ready = False

    def feed(self, chunk):
        self.buffer.extend(chunk)
        if len(self.buffer) > MAX_FRAME+65536: raise ValueError('MP4 buffer exceeds bound')
        while len(self.buffer) >= 8:
            size = int.from_bytes(self.buffer[:4], 'big')
            if size < 8 or size > MAX_FRAME: raise ValueError('Invalid MP4 size')
            if len(self.buffer) < size: return
            body = bytes(self.buffer[:size]); del self.buffer[:size]
            kind = body[4:8]
            if kind == b'ftyp':
                if self.initial or self.ready: raise ValueError('Unexpected MP4 initialization')
                if len(body) > MAX_INIT: raise ValueError('Oversized MP4 initialization')
                self.initial = body
            elif kind == b'moov':
                if not self.initial or self.ready or b'avcC' not in body: raise ValueError('Invalid H.264 initialization')
                self.initial += body
                if len(self.initial) > MAX_INIT: raise ValueError('Oversized MP4 initialization')
                for k, data in boxes(body[8:]):
                    if k == b'mvex':
                        for t, d in boxes(data):
                            if t == b'trex' and len(d) == 24:
                                self.defaults[int.from_bytes(d[4:8], 'big')] = int.from_bytes(d[20:24], 'big')
                                self.default_sizes[int.from_bytes(d[4:8], 'big')] = int.from_bytes(d[16:20], 'big')
                self.ready = True; self.emit('init', self.initial, True, 0)
            elif kind == b'moof':
                if not self.ready or self.fragment: raise ValueError('Unexpected video fragment')
                self.fragment = body
            elif kind == b'mdat':
                if not self.fragment: raise ValueError('Missing fragment header')
                sync, count = fragment_info(self.fragment, self.defaults, len(body)-8, self.default_sizes)
                packet = self.fragment+body
                if len(packet) > MAX_FRAME: raise ValueError('Oversized video fragment')
                self.emit('packet', packet, sync, count); self.fragment = None
            elif kind not in (b'free', b'sidx', b'styp', b'mfra'):
                raise ValueError('Unsupported live MP4 box')
            elif self.fragment:
                raise ValueError('Unexpected box inside a video fragment')

    def finish(self):
        if self.buffer or self.fragment or not self.ready: raise ValueError('Truncated live MP4')


class JpegParser:
    def __init__(self, content_type, emit):
        match = re.fullmatch(r'multipart/x-mixed-replace\s*;\s*boundary="?([A-Za-z0-9_-]{1,70})"?', content_type, re.I)
        if not match: raise ValueError('Invalid JPEG stream type')
        self.boundary = b'--'+match[1].encode()
        self.emit, self.buffer, self.length = emit, bytearray(), None

    def feed(self, chunk):
        self.buffer.extend(chunk)
        if len(self.buffer) > MAX_FRAME+65536: raise ValueError('JPEG buffer exceeds bound')
        while True:
            if self.length is None:
                end = self.buffer.find(b'\r\n\r\n')
                if end < 0:
                    if len(self.buffer) > 2048: raise ValueError('Invalid JPEG headers')
                    return
                if end > 2048: raise ValueError('JPEG headers exceed bound')
                lines = bytes(self.buffer[:end]).lstrip(b'\r\n').split(b'\r\n')
                if lines[0] != self.boundary: raise ValueError('Invalid JPEG boundary')
                headers = {}
                for line in lines[1:]:
                    key, sep, value = line.partition(b':')
                    key = key.lower().strip()
                    if not sep or key in headers: raise ValueError('Invalid JPEG headers')
                    headers[key] = value.strip()
                raw = headers.get(b'content-length', b'')
                if not raw.isdigit() or headers.get(b'content-type') != b'image/jpeg': raise ValueError('Invalid JPEG part')
                self.length = int(raw)
                if not 4 <= self.length <= MAX_FRAME: raise ValueError('Invalid JPEG length')
                del self.buffer[:end+4]
            if len(self.buffer) < self.length+2: return
            data = bytes(self.buffer[:self.length])
            if data[:2] != b'\xff\xd8' or data[-2:] != b'\xff\xd9' or self.buffer[self.length:self.length+2] != b'\r\n': raise ValueError('Incomplete JPEG frame')
            del self.buffer[:self.length+2]; self.length = None
            self.emit('packet', data, True, 1)

    def finish(self):
        if self.length is not None or self.buffer.strip(b'\r\n'): raise ValueError('Truncated JPEG stream')


class Source:
    def __init__(self, target, opener=open_http, clock=time.monotonic):
        self.target, self.opener, self.clock = target, opener, clock
        self.condition, self.stop = threading.Condition(), threading.Event()
        self.init, self.packets, self.sequence, self.bytes = b'', deque(), 0, 0
        self.clients, self.touched, self.seen = 0, clock(), clock()
        self.connection, self.thread = None, None
        self.mux = None
        self.samples = deque(maxlen=240)

    def start(self):
        self.thread = threading.Thread(target=self.read, daemon=True, name='ccc-shared-preview')
        self.thread.start()

    def publish(self, kind, body, sync, samples):
        with self.condition:
            if self.stop.is_set(): return
            if kind == 'init': self.init = body
            else:
                self.sequence += 1
                self.packets.append((self.sequence, body, sync))
                self.bytes += len(body); self.seen = self.clock()
                self.samples.append((self.seen, samples))
                while len(self.packets) > 64 or sum(len(p[1]) for p in self.packets) > MAX_FRAME:
                    self.packets.popleft()
            self.condition.notify_all()

    def close(self):
        self.stop.set()
        connection = self.connection
        if connection:
            try:
                if connection.sock: connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            connection.close()
        if self.mux: self.mux.close()
        with self.condition: self.condition.notify_all()

    def read(self):
        try:
            connection, response = self.opener(self.target['origin'], self.target['path'])
            self.connection = connection
            kind = response.getheader('Content-Type', '')
            if self.target.get('transport') == 'ccc-h264':
                import h264_wire
                import native_h264_mux
                if (kind != h264_wire.CONTENT_TYPE
                        or response.getheader('X-Camera-Id', '') != self.target['key'][1]
                        or response.getheader('X-Capture-Generation', '') != self.target['captureGeneration']):
                    raise ValueError('Native preview source identity changed')
                parser = Mp4Parser(self.publish)
                self.mux = native_h264_mux.Mux(self.target['width'], self.target['height'], parser.feed, parser.finish)
                while not self.stop.is_set():
                    try: record = h264_wire.read_record(response)
                    except EOFError:
                        self.mux.finish(); break
                    self.mux.push(*record)
                    if not self.clients and self.clock()-self.touched > IDLE_SECONDS: break
                    if self.clock()-self.seen > 6: break
                return
            if self.target['codec'] == 'mp4':
                if kind.split(';')[0] != 'video/mp4': raise ValueError('Unexpected video type')
                parser = Mp4Parser(self.publish)
            else: parser = JpegParser(kind, self.publish)
            while not self.stop.is_set():
                chunk = response.read1(65536)
                if not chunk: parser.finish(); break
                parser.feed(chunk)
                if not self.clients and self.clock()-self.touched > IDLE_SECONDS: break
                if self.clock()-self.seen > 6: break
        except (OSError, ValueError, http.client.HTTPException): pass
        finally: self.close()

    def initial(self):
        with self.condition:
            syncs = [p[0] for p in self.packets if p[2]]
            if not syncs or self.target['codec'] == 'mp4' and not self.init: return None
            first = syncs[-1]
            return self.init, [(n, data) for n, data, _ in self.packets if n >= first]

    def after(self, previous):
        with self.condition:
            batch = [(n, data) for n, data, _ in self.packets if n > previous]
            if batch and batch[0][0] != previous+1: raise ValueError('Viewer fell behind')
            return batch


class Relay:
    def __init__(self, resolver, opener=open_http, clock=time.monotonic):
        self.resolver, self.opener, self.clock = resolver, opener, clock
        self.lock, self.sources, self.fallback_until, self.retry_at = threading.Lock(), {}, {}, {}

    def acquire(self, node, camera_id, codec):
        target = self.resolver.resolve(node, camera_id, codec)
        key = target['key']
        with self.lock:
            # A request resolved before another thread completed a handover
            # must never tear down that newer source when it reaches this lock.
            self.resolver.confirm(target)
            now = self.clock()
            for old_key, old in list(self.sources.items()):
                if old_key != key and old.stop.is_set() and not old.clients:
                    self.sources.pop(old_key, None)
            source = self.sources.get(key)
            if codec == 'mp4' and now < self.fallback_until.get(key, 0): raise ValueError('Native fallback is active')
            if codec == 'mp4' and source and not source.stop.is_set() and source.target['codec'] == 'mjpeg' and source.clients:
                raise ValueError('Native viewers are active')
            if source and (source.stop.is_set() or source.target['signature'] != target['signature'] or source.target['codec'] != codec):
                old_codec = source.target['codec']; source.close()
                if source.thread: source.thread.join(3.5)
                if source.thread and source.thread.is_alive(): raise ValueError('Previous source is closing')
                del self.sources[key]; source = None
                if old_codec == 'mp4' and codec == 'mjpeg': self.fallback_until[key] = now+120
            if source is None:
                if now < self.retry_at.get(key, 0): raise ValueError('Preview reconnecting')
                if len(self.sources) >= 32: raise ValueError('Preview source limit reached')
                self.retry_at[key] = now+1
                source = Source(target, self.opener, self.clock); self.sources[key] = source
            with source.condition:
                if source.clients >= MAX_CLIENTS: raise ValueError('Preview viewer limit reached')
                source.clients += 1; source.touched = now
            if source.thread is None: source.start()
            return source

    def release(self, source):
        with source.condition:
            source.clients = max(0, source.clients-1); source.touched = self.clock()

    def status(self):
        """Delivery counters only; no media, credentials or original-file paths."""
        with self.lock:
            result = []
            for source in self.sources.values():
                with source.condition:
                    samples = [(stamp,count) for stamp,count in source.samples if stamp >= self.clock()-5]
                    elapsed = samples[-1][0]-samples[0][0] if len(samples)>1 else 0
                    result.append({'cameraId':source.target['key'][1], 'codec':source.target['codec'],
                                   'viewers':source.clients, 'connected':not source.stop.is_set(),
                                   'bytesReceived':source.bytes, 'packets':source.sequence,
                                   'receivedFps':round(sum(count for _,count in samples[1:])/elapsed,2) if elapsed>0 else None,
                                   'frameAgeSeconds':round(max(0,self.clock()-source.seen),3)})
            return {'enabled':True,'sources':result}

    def serve(self, handler, query):
        source = None
        sent = False
        try:
            params = parse_qs(query, strict_parsing=True)
            if set(params) != {'node', 'cameraId', 'format'} or any(len(v) != 1 for v in params.values()): raise ValueError('Invalid preview request')
            source = self.acquire(params['node'][0], params['cameraId'][0], params['format'][0])
            with source.condition:
                source.condition.wait_for(lambda: source.stop.is_set() or source.initial(), 6)
                initial = source.initial()
                if source.stop.is_set() or not initial: raise ValueError('Preview is waiting for fresh frames')
            handler.connection.settimeout(3)
            handler.send_response(200)
            handler.send_header('Content-Type', 'video/mp4' if source.target['codec'] == 'mp4' else 'multipart/x-mixed-replace; boundary=frame')
            handler.send_header('Cache-Control', 'no-store'); handler.send_header('Connection', 'close')
            if handler.headers.get('Origin') == source.target['origin']:
                handler.send_header('Access-Control-Allow-Origin',source.target['origin'])
                handler.send_header('Vary','Origin')
            handler.end_headers(); sent = True
            init, batch = initial
            if init: handler.wfile.write(init)
            while not source.stop.is_set():
                for previous, data in batch:
                    if source.target['codec'] == 'mjpeg': data = b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '+str(len(data)).encode()+b'\r\n\r\n'+data+b'\r\n'
                    handler.wfile.write(data); handler.wfile.flush()
                with source.condition:
                    if not source.condition.wait_for(lambda: source.stop.is_set() or source.sequence > previous, 5): break
                    batch = source.after(previous)
        except (OSError, ValueError, http.client.HTTPException):
            if not sent: handler.reply(503, {'error': 'Shared preview reconnecting; camera originals are unchanged.'})
        finally:
            if source: self.release(source)
            handler.close_connection = True

    def close(self):
        with self.lock:
            for source in self.sources.values(): source.close()
