"""Bounded video readers for frames already owned by the companion worker.

No camera is opened or configured here. A native recording muxes original JPEG
packets into Matroska on demand; preview and trigger capture keep their owner.
"""
from collections import deque
import io
import logging
import math
import threading
import time
import uuid

from PIL import Image
import recording_stream
import live_preview
import native_h264

FRESH_SECONDS = 2.0
CLIENT_SECONDS = 5.0
MAX_FRAME_BYTES = 16 * 1024 * 1024
LOGGER = logging.getLogger(__name__)


def camera_rate(camera):
    """Read the existing capture command's configured FPS, without changing it."""
    args = getattr(getattr(camera, 'process', None), 'args', ())
    if not isinstance(args, (list, tuple)):
        return 0.0
    for flag in ('--framerate', '-framerate'):
        try:
            rate = float(args[args.index(flag) + 1])
            return rate if math.isfinite(rate) and rate > 0 else 0.0
        except (ValueError, IndexError, TypeError):
            pass
    return 0.0


class NativeVideo:
    def __init__(self):
        self.condition = threading.Condition()
        self.generation = ''
        self.camera_id = ''
        self.rate = 0.0
        self.frame = None
        self.sequence = 0
        self.seen = 0.0
        self.dimensions = None
        self.times = deque(maxlen=240)
        self.clients = threading.BoundedSemaphore(8)
        self.preview = live_preview.HardwarePreview(self)
        self.encoded = native_h264.NativeH264()
        self.native_owner = False

    def configure(self, camera):
        self.preview.invalidate()
        with self.condition:
            self.generation = uuid.uuid4().hex
            self.camera_id = str(camera.info.get('id', ''))
            self.native_owner = getattr(camera, 'native_owner', False)
            self.encoded.configure(self.generation, self.camera_id)
            self.rate = camera_rate(camera)
            self.frame = None
            self.dimensions = None
            self.seen = 0.0
            self.times.clear()
            self.condition.notify_all()
            return self.generation

    def publish(self, frame, generation):
        if (not isinstance(frame, bytes) or not 1024 <= len(frame) <= MAX_FRAME_BYTES
                or frame[:2] != b'\xff\xd8' or frame[-2:] != b'\xff\xd9'):
            return False
        with self.condition:
            if generation != self.generation:
                return False
            if self.dimensions is None:
                try:
                    with Image.open(io.BytesIO(frame)) as image:
                        if image.format != 'JPEG':
                            return False
                        self.dimensions = image.size
                except (OSError, ValueError):
                    return False
            self.frame = frame
            self.sequence += 1
            self.seen = time.monotonic()
            self.times.append(self.seen)
            self.condition.notify_all()
            return True

    def state(self):
        with self.condition:
            if (self.frame is None or self.dimensions is None or not self.camera_id
                    or time.monotonic() - self.seen > FRESH_SECONDS or not math.isfinite(self.rate) or self.rate <= 0):
                return None
            times = [stamp for stamp in self.times if stamp >= time.monotonic() - 3]
            observed = ((len(times) - 1) / (times[-1] - times[0])
                        if len(times) >= 2 and times[-1] > times[0] else self.rate)
            width, height = self.dimensions
            plan = {'available': True, 'cameraId': self.camera_id,
                    'captureGeneration': self.generation,
                    'width': width, 'height': height, 'fps': round(observed, 2),
                    'targetFps': self.rate, 'maxTargetFps': self.rate,
                    'recordingCodec': 'mjpeg'}
            if self.native_owner:
                plan['captureBackend'] = 'picamera2-dual'
        transport = recording_stream.recording_transport(plan)
        if transport:
            plan['recording'] = transport
        preview = self.encoded.capability(plan) if self.native_owner else self.preview.capability(plan)
        if preview:
            plan['livePreview'] = preview
        return plan

    def serve_recording(self, handler):
        plan = self.state()
        if not plan or 'recording' not in plan:
            handler.send_error(503, 'Native recording is waiting for fresh camera frames')
            return
        recording_stream.serve_recording(handler, 'http://127.0.0.1:8091/stream.mjpg', plan)

    def serve_mjpeg(self, handler):
        if self.state() is None:
            handler.send_error(503, 'Native preview is waiting for fresh camera frames')
            return
        if not self.clients.acquire(blocking=False):
            handler.send_error(503, 'Native preview capacity is busy')
            return
        try:
            handler.connection.settimeout(CLIENT_SECONDS)
            handler.send_response(200)
            handler.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('Connection', 'close')
            handler.end_headers()
            previous = -1
            with self.condition:
                generation = self.generation
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.sequence != previous
                                            or self.generation != generation, FRESH_SECONDS)
                    if (self.generation != generation or self.frame is None
                            or time.monotonic() - self.seen > FRESH_SECONDS):
                        if self.generation == generation and self.frame is not None:
                            LOGGER.warning('Native stream paused: no fresh camera frame for %.2f seconds', time.monotonic() - self.seen)
                        break
                    frame, previous = self.frame, self.sequence
                handler.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '
                                    + str(len(frame)).encode() + b'\r\n\r\n' + frame + b'\r\n')
                handler.wfile.flush()
        except (OSError, ValueError):
            pass
        finally:
            handler.close_connection = True
            self.clients.release()
