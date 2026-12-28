"""Opt-in, shared hardware-H.264 live delivery of already-owned JPEG frames.

No camera handles, recordings, source files, or camera settings are changed.
Only one encoder is shared by all viewers. Slow clients disconnect rather than
queueing frames. The encoder exits when idle or its source generation changes.
"""
import portal_origins
from collections import deque
import json
import math
from pathlib import Path
import shutil
import subprocess
import threading
import time

CONFIG = Path('/etc/tcamera-live-preview.json')
MAX_BOX = 16 * 1024 * 1024
IDLE_SECONDS = 8
PROBE_LOCK = threading.Lock()
PROBE_RESULT = None
SOFTWARE_RESULT = None


def enabled():
    try:
        value = json.loads(CONFIG.read_text())
        return isinstance(value, dict) and value.get('hardwareH264') is True
    except (OSError, ValueError, TypeError):
        return False


def hardware_available():
    global PROBE_RESULT
    with PROBE_LOCK:
        if PROBE_RESULT is None:
            executable = shutil.which('ffmpeg')
            try:
                # Synthetic frames, never a second camera owner or shell command.
                test = subprocess.run([executable, '-hide_banner', '-loglevel', 'error',
                    '-f', 'lavfi', '-i', 'color=size=128x128:rate=30', '-frames:v', '3',
                    '-c:v', 'h264_v4l2m2m', '-f', 'null', '-'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
                PROBE_RESULT = test.returncode == 0
            except (OSError, TypeError, subprocess.TimeoutExpired):
                PROBE_RESULT = False
        return PROBE_RESULT


def software_available():
    global SOFTWARE_RESULT
    with PROBE_LOCK:
        if SOFTWARE_RESULT is None:
            try:
                result = subprocess.run([shutil.which('ffmpeg'), '-hide_banner', '-loglevel', 'error',
                    '-f', 'lavfi', '-i', 'color=size=128x128:rate=30', '-frames:v', '3',
                    '-c:v', 'libx264', '-threads', '1', '-f', 'null', '-'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
                SOFTWARE_RESULT = result.returncode == 0
            except (OSError, TypeError, subprocess.TimeoutExpired):
                SOFTWARE_RESULT = False
        return SOFTWARE_RESULT


def command(width, height, fps, encoder='h264_v4l2m2m'):
    # This preview transport's hardware envelope is not a sensor/FPS setting.
    # Unsupported sizes fall back to native MJPEG; nothing reduces capture FPS.
    if (width < 16 or height < 16 or width % 2 or height % 2
            or width > 8192 or height > 8192 or width * height > 16777216
            or not math.isfinite(fps) or fps <= 0):
        raise ValueError('Live transport does not support this output')
    if encoder not in ('h264_v4l2m2m', 'libx264'):
        raise ValueError('Unsupported live encoder')
    if encoder == 'h264_v4l2m2m' and (width > 1920 or height > 1920 or width * height > 1920 * 1088):
        raise ValueError('Hardware live transport does not support this output')
    # Wi-Fi-friendly live copy only; original JPEG recording packets are untouched.
    bitrate = max(750000, min(12000000, round(width * height * fps * .06)))
    return [shutil.which('ffmpeg') or '/usr/bin/ffmpeg', '-hide_banner', '-loglevel', 'error',
        '-threads', '2', '-probesize', '32768', '-analyzeduration', '0',
        '-f', 'image2pipe', '-framerate', f'{fps:g}', '-use_wallclock_as_timestamps', '1',
        '-vcodec', 'mjpeg', '-i', 'pipe:0', '-an', '-vf', 'format=yuv420p',
        '-vsync', '0', '-c:v', encoder,
        *(['-preset', 'ultrafast', '-tune', 'zerolatency', '-threads', '2'] if encoder == 'libx264' else []),
        '-b:v', str(bitrate),
        '-g', str(max(1, round(fps / 2))), '-bf', '0', '-bsf:v', 'extract_extradata',
        '-movflags', 'delay_moov+default_base_moof+frag_keyframe',
        '-video_track_timescale', '90000', '-flush_packets', '1', '-f', 'mp4', 'pipe:1']


def read_box(stream):
    def exact(count):
        parts = bytearray()
        while len(parts) < count:
            piece = stream.read(count - len(parts))
            if not piece:
                raise EOFError('Hardware live stream ended')
            parts.extend(piece)
        return bytes(parts)
    header = exact(8)
    size = int.from_bytes(header[:4], 'big')
    if size < 8 or size > MAX_BOX:
        raise ValueError('Invalid live MP4 box')
    return header[4:8], header + exact(size - 8)


class HardwarePreview:
    def __init__(self, source, encoder='h264_v4l2m2m', is_enabled=None):
        self.source = source
        self.encoder = encoder
        self.is_enabled = is_enabled or enabled
        self.lock = threading.Condition()
        self.job = None
        self.probed = False
        self.supported = False
        self.retry_at = 0

    def probe(self):
        if self.probed or not self.is_enabled():
            return
        self.probed = True
        def run():
            self.supported = software_available() if self.encoder == 'libx264' else hardware_available()
        threading.Thread(target=run, daemon=True, name='live-h264-probe').start()

    def capability(self, plan):
        self.probe()
        if not self.is_enabled() or not self.supported or time.monotonic() < self.retry_at:
            return None
        try:
            command(plan['width'], plan['height'], plan['fps'], self.encoder)
        except ValueError:
            return None
        return {'version': 1, 'codec': 'h264', 'container': 'fragmented-mp4',
                'path': '/controls/live.mp4', 'sharedEncoder': True}

    def invalidate(self):
        with self.lock:
            if self.job:
                self.job['stop'].set()
                try: self.job['process'].terminate()
                except OSError: pass
            self.lock.notify_all()

    def start(self, plan):
        generation = self.source.generation
        with self.lock:
            job = self.job
            if job and job['generation'] == generation and not job['stop'].is_set():
                return job
            process = subprocess.Popen(command(plan['width'], plan['height'], plan['fps'], self.encoder),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            job = dict(process=process, stop=threading.Event(), generation=generation,
                       init=b'', fragments=deque(maxlen=8), sequence=0, clients=0,
                       touched=time.monotonic(), output=time.monotonic(), bytes=0)
            self.job = job
            threading.Thread(target=self.feed, args=(job,), daemon=True, name='live-h264-feed').start()
            threading.Thread(target=self.read, args=(job,), daemon=True, name='live-h264-read').start()
            threading.Thread(target=self.watch, args=(job,), daemon=True, name='live-h264-watch').start()
            return job

    def watch(self, job):
        # A blocked hardware pipe cannot be allowed to outlive its viewers.
        while not job['stop'].wait(.5):
            now = time.monotonic()
            with self.lock:
                expired = (now - job['output'] > 8 or
                    not job['clients'] and now - job['touched'] > IDLE_SECONDS or
                    self.source.generation != job['generation'] or not self.is_enabled())
                if not expired: continue
                job['stop'].set()
                try: job['process'].kill()
                except OSError: pass
                self.lock.notify_all()

    def feed(self, job):
        previous = -1
        process = job['process']
        try:
            while not job['stop'].is_set():
                with self.source.condition:
                    self.source.condition.wait_for(lambda: self.source.sequence != previous
                        or self.source.generation != job['generation'], 1)
                    if (self.source.generation != job['generation'] or
                            time.monotonic() - self.source.seen > 3):
                        break
                    if self.source.sequence == previous:
                        continue
                    frame, previous = self.source.frame, self.source.sequence
                with self.lock:
                    if not job['clients'] and time.monotonic() - job['touched'] > IDLE_SECONDS:
                        break
                # Latest complete exposure only. Pipe backpressure cannot slow
                # the capture owner, and no unbounded JPEG queue is accumulated.
                view = memoryview(frame)
                while view and not job['stop'].is_set():
                    written = process.stdin.write(view)
                    if not written: raise OSError('Live encoder pipe closed')
                    view = view[written:]
        except (OSError, ValueError):
            pass
        finally:
            job['stop'].set()
            try:
                process.terminate()
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=2)
            except OSError:
                pass
            for stream in (process.stdin, process.stdout):
                try: stream.close()
                except (OSError, ValueError): pass
            with self.lock:
                self.lock.notify_all()

    def read(self, job):
        initial = bytearray()
        fragment = b''
        try:
            while not job['stop'].is_set():
                kind, body = read_box(job['process'].stdout)
                if kind in (b'ftyp', b'moov'):
                    initial.extend(body)
                    if len(initial) > 1024 * 1024:
                        raise ValueError('Oversized live initialization')
                    if kind == b'moov':
                        with self.lock:
                            job['init'] = bytes(initial)
                elif kind == b'moof':
                    fragment = body
                elif kind == b'mdat' and fragment:
                    fragment += body
                    with self.lock:
                        job['sequence'] += 1
                        job['fragments'].append((job['sequence'], fragment))
                        job['bytes'] += len(fragment)
                        job['output'] = time.monotonic()
                        while sum(len(item[1]) for item in job['fragments']) > MAX_BOX:
                            job['fragments'].popleft()
                        self.lock.notify_all()
                    fragment = b''
        except (EOFError, OSError, ValueError):
            pass
        finally:
            job['stop'].set()
            try: job['process'].terminate()
            except OSError: pass
            with self.lock:
                self.lock.notify_all()

    def serve(self, handler):
        plan = self.source.state()
        if not plan or not self.capability(plan):
            handler.send_error(503, 'Hardware live preview unavailable; use native MJPEG')
            return
        if not self.source.clients.acquire(blocking=False):
            handler.send_error(503, 'Live preview capacity is busy')
            return
        job = None
        try:
            job = self.start(plan)
            with self.lock:
                job['clients'] += 1
                ready = self.lock.wait_for(lambda: job['stop'].is_set() or
                    job['init'] and job['fragments'], timeout=6)
                if not ready or job['stop'].is_set():
                    self.retry_at = time.monotonic() + 60
                    handler.send_error(503, 'Hardware preview starting failed; use native MJPEG')
                    return
                previous, first = job['fragments'][-1]
                initial = job['init']
            handler.connection.settimeout(4)
            handler.send_response(200)
            handler.send_header('Content-Type', 'video/mp4')
            handler.send_header('Cache-Control', 'no-store')
            origin = handler.headers.get('Origin', '')
            if (origin in getattr(self, 'origins', ()) or portal_origins.allowed(origin)):
                handler.send_header('Access-Control-Allow-Origin', origin)
                handler.send_header('Vary', 'Origin')
            handler.send_header('Connection', 'close')
            handler.end_headers()
            handler.wfile.write(initial + first)
            handler.wfile.flush()
            while True:
                with self.lock:
                    ready = self.lock.wait_for(lambda: job['sequence'] > previous or
                        job['stop'].is_set(), timeout=4)
                    if not ready or job['stop'].is_set():
                        break
                    waiting = [(seq, data) for seq, data in job['fragments'] if seq > previous]
                    if not waiting or waiting[0][0] != previous + 1:
                        break  # A slow client must reconnect at a fresh keyframe.
                for previous, data in waiting:
                    handler.wfile.write(data)
                    handler.wfile.flush()
        except (OSError, ValueError):
            pass
        finally:
            if job:
                with self.lock:
                    job['clients'] -= 1
                    job['touched'] = time.monotonic()
            self.source.clients.release()
            handler.close_connection = True
