"""Bounded, original-JPEG pre-roll in the existing loopback capture service.

This is a byte-reference ring, never another camera, encoder or analysis loop.
Every recording receives an atomic history boundary, then contiguous new
exposures. Missing/evicted frames and camera restarts close that recording;
they are never padded or silently replaced with a lower frame rate.
"""
from collections import deque, namedtuple
import json
import math
import threading
import time
from urllib.parse import parse_qs, urlsplit

from recording_stream import validated_plan

MAX_SECONDS = 5.0
MAX_BYTES = 128 * 1024**2
MAX_FRAMES = 720
MAX_FRAME_BYTES = 32 * 1024**2
MAX_READERS = 2
BOUNDARY = b"ccc-preroll"
Frame = namedtuple('Frame', 'sequence epoch monotonic jpeg')


class FrameRing:
    def __init__(self, max_bytes=MAX_BYTES, max_seconds=MAX_SECONDS,
                 max_frames=MAX_FRAMES, clock=time.monotonic):
        self.max_bytes = max_bytes
        self.max_seconds = max_seconds
        self.max_frames = max_frames
        self.clock = clock
        self.condition = threading.Condition()
        self.readers = threading.BoundedSemaphore(MAX_READERS)
        self.frames = deque()
        self.bytes = 0
        self.sequence = 0
        self.generation = 0
        self.owner = None
        self.camera_id = ''
        self.plan = None
        self.signature = ''

    def activate(self, camera_id, plan, owner):
        try:
            selected = validated_plan(plan)
            signature = json.dumps(plan, sort_keys=True, separators=(',', ':'))
        except (ValueError, TypeError, OverflowError):
            # Optional recording support must never impose the recorder's plan
            # limits on the independently running live camera (e.g. a future
            # high-rate sensor). Such cameras simply have no pre-roll capability.
            self.clear()
            return False
        with self.condition:
            self.generation += 1
            self.owner, self.camera_id = owner, str(camera_id)
            self.plan, self.signature = selected, signature
            self.frames.clear()
            self.bytes = 0
            self.condition.notify_all()
            return True

    def clear(self, owner=None):
        with self.condition:
            if owner is not None and owner != self.owner:
                return
            self.generation += 1
            self.owner, self.camera_id, self.plan = None, '', None
            self.frames.clear()
            self.bytes = 0
            self.condition.notify_all()

    def append(self, owner, jpeg, epoch):
        # The immutable JPEG already belongs to the camera's normal reader.
        # Do not decode/copy it, acquire an encoder, or change its capture plan.
        if (not isinstance(jpeg, bytes) or not jpeg.startswith(b'\xff\xd8')
                or not jpeg.endswith(b'\xff\xd9') or len(jpeg) > MAX_FRAME_BYTES):
            return
        now = self.clock()
        with self.condition:
            if self.owner is None or owner != self.owner:
                return
            self.sequence += 1
            if len(jpeg) > self.max_bytes:
                self.frames.clear()
                self.bytes = 0
                self.condition.notify_all()
                return
            self.frames.append(Frame(self.sequence, float(epoch), now, jpeg))
            self.bytes += len(jpeg)
            while self.frames and (self.bytes > self.max_bytes
                    or len(self.frames) > self.max_frames
                    or self.frames[0].monotonic < now - self.max_seconds):
                self.bytes -= len(self.frames.popleft().jpeg)
            self.condition.notify_all()

    def capabilities(self):
        with self.condition:
            fresh = bool(self.frames and self.clock() - self.frames[-1].monotonic <= 2)
            fps = self.plan['targetFps'] if self.plan else 1
            retained = ((self.frames[-1].monotonic - self.frames[0].monotonic + 1 / fps)
                        if fresh else 0)
            return dict(available=fresh, version=1, maxSeconds=self.max_seconds,
                        maxBytes=self.max_bytes, retainedSeconds=round(min(self.max_seconds, retained), 4),
                        retainedFrames=len(self.frames) if fresh else 0,
                        retainedBytes=self.bytes if fresh else 0,
                        cameraId=self.camera_id, generation=self.generation,
                        plan=dict(self.plan) if self.plan else None,
                        codec='mjpeg', originalPackets=True, maxReaders=MAX_READERS)

    def snapshot(self, camera_id, plan, seconds):
        with self.condition:
            if (self.camera_id != camera_id or self.plan != validated_plan(plan)
                    or not self.frames or self.clock() - self.frames[-1].monotonic > 2):
                raise OSError('Pre-roll camera or capture plan is not ready')
            now = self.clock()
            wanted = max(0, round(seconds * self.plan['targetFps']))
            frames = [frame for frame in self.frames if frame.monotonic >= now - seconds]
            frames = frames[-wanted:] if wanted else []
            # The boundary sequence is atomic even when there is no requested
            # history; the next frame must be exactly this exposure + 1.
            boundary = self.frames[-1]
            return self.generation, deque(frames), boundary

    def next_frame(self, generation, previous, timeout=6):
        deadline = self.clock() + timeout
        with self.condition:
            while True:
                if self.generation != generation or self.owner is None:
                    raise OSError('Camera restarted or capture plan changed during pre-roll recording')
                if self.frames and self.frames[-1].sequence > previous:
                    frame = next((item for item in self.frames if item.sequence > previous), None)
                    if frame is None or frame.sequence != previous + 1:
                        raise OSError('Original camera frames were evicted before this recorder could read them')
                    return frame
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise OSError('Camera stopped producing original recording frames')
                self.condition.wait(min(.25, remaining))


def _number(query, name, minimum, maximum):
    value = float(query[name][0])
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError('Invalid pre-roll ' + name)
    return value


def serve(handler, ring):
    """Return False for unrelated routes; all new routes remain loopback only."""
    parsed = urlsplit(handler.path)
    if parsed.path == '/preroll-state':
        payload = json.dumps(ring.capabilities(), separators=(',', ':')).encode()
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(payload)))
        handler.send_header('Cache-Control', 'no-store')
        handler.end_headers()
        handler.wfile.write(payload)
        return True
    if parsed.path != '/preroll.mjpg':
        return False
    headers_sent = False
    acquired = False
    try:
        query = parse_qs(parsed.query, strict_parsing=True)
        if set(query) != {'cameraId', 'width', 'height', 'fps', 'preRollSeconds', 'seconds'} or any(len(v) != 1 for v in query.values()):
            raise ValueError('Invalid bounded pre-roll stream request')
        camera_id = query['cameraId'][0]
        if not camera_id or len(camera_id) > 100:
            raise ValueError('Invalid pre-roll camera')
        width, height = _number(query, 'width', 16, 8192), _number(query, 'height', 16, 8192)
        if width != int(width) or height != int(height):
            raise ValueError('Invalid pre-roll dimensions')
        plan = validated_plan(dict(width=int(width), height=int(height),
                                   targetFps=_number(query, 'fps', 1, 120)))
        requested = _number(query, 'preRollSeconds', 0, MAX_SECONDS)
        seconds = _number(query, 'seconds', 1, 60)
        acquired = ring.readers.acquire(blocking=False)
        if not acquired:
            raise OSError('Original pre-roll recording capacity is busy')
        generation, history, boundary = ring.snapshot(camera_id, plan, requested)
        pre_frames = len(history)
        pre_seconds = ((history[-1].epoch - history[0].epoch + 1 / plan['targetFps']) if history else 0)
        post_frames = round(seconds * plan['targetFps'])
        headers = {'Camera-Id': camera_id, 'Width': plan['width'], 'Height': plan['height'],
                   'FPS': plan['targetFps'], 'Generation': generation,
                   'Pre-Roll-Frames': pre_frames, 'Pre-Roll-Seconds': round(pre_seconds, 6),
                   'Pre-Roll-Requested': requested, 'Post-Frames': post_frames,
                   'First-Epoch': history[0].epoch if history else boundary.epoch,
                   'Boundary-Sequence': boundary.sequence}
        handler.connection.settimeout(5)
        handler.send_response(200)
        handler.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=' + BOUNDARY.decode())
        handler.send_header('Cache-Control', 'no-store')
        for key, value in headers.items():
            handler.send_header('X-CCC-' + key, str(value))
        handler.end_headers()
        headers_sent = True

        def write(frame):
            handler.wfile.write(b'--' + BOUNDARY + b'\r\nContent-Type: image/jpeg\r\nContent-Length: '
                + str(len(frame.jpeg)).encode() + b'\r\nX-CCC-Sequence: ' + str(frame.sequence).encode()
                + b'\r\nX-CCC-Captured-Epoch: ' + str(frame.epoch).encode() + b'\r\n\r\n')
            handler.wfile.write(frame.jpeg)
            handler.wfile.write(b'\r\n')
            handler.wfile.flush()

        while history:
            # Release references as each original packet leaves the snapshot.
            # A slow subscriber holds at most one bounded five-second snapshot.
            if ring.generation != generation:
                raise OSError('Camera changed while sending original pre-roll')
            write(history.popleft())
        previous = boundary.sequence
        for _ in range(post_frames):
            frame = ring.next_frame(generation, previous)
            write(frame)
            previous = frame.sequence
        handler.wfile.write(b'--' + BOUNDARY + b'--\r\n')
        handler.wfile.flush()
    except (OSError, ValueError, KeyError, OverflowError):
        if not headers_sent:
            handler.send_error(503, 'Original pre-roll stream is unavailable for this camera plan')
        # A post-header interruption closes the finite stream. The source-local
        # recorder validates every expected packet before it can finalize.
    finally:
        if acquired:
            ring.readers.release()
        handler.close_connection = True
    return True
