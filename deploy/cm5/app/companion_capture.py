#!/usr/bin/env python3
import json
import pipeline_cleanup
import os
import queue
import re
import signal
import statistics
import subprocess
import threading
import time
import uuid
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import camera_catalog
import camera_framing
import recording_stream
import camera_runtime
import motion_preroll

EVENTS = Path(os.environ.get("TCAMERA_EVENTS", "/var/lib/tcamera-hub/events"))
STATUS = EVENTS / ".companion-status.json"
CAPTURE_PATTERN = EVENTS / ".imx219-%06d.jpg"
EVENT_PATTERN = "event-*.jpg"
HISTORY_PATTERN = "history-*.jpg"
HISTORY_SOURCE_RE = re.compile(r"^history-\d{9}-\d+-\d{10}\.jpg$")
URGENT_PATTERN = ".urgent-event-*.json"
CAMERA_BASE = os.environ["TCAMERA_URL"].rstrip("/")
RPICAM_STILL = camera_runtime.rpicam_binary("rpicam-still") or "rpicam-still"
RPICAM_VID = camera_runtime.rpicam_binary("rpicam-vid") or "rpicam-vid"
TRIGGER_POLL_SECONDS = 0.10
TRIGGER_FRAME_DEADLINE_SECONDS = 2.0
TRIGGER_STAGE_PREFIX = ".trigger-frame-"
FRAME_HISTORY_SECONDS = 12.0
FRAME_HISTORY_MAX = 96
live_lock = threading.Lock()
live_until = 0.0
latest_live_frame = None
latest_live_epoch = 0.0
latest_live_plan = {}
live_frame_times = deque(maxlen=120)
frame_history = deque(maxlen=FRAME_HISTORY_MAX)
preroll_ring = motion_preroll.FrameRing()
trigger_clock_lock = threading.Lock()
trigger_clock_offsets = deque(maxlen=32)
main_heartbeat = time.monotonic()
worker_state_lock = threading.Lock()
trigger_queue = queue.Queue()
trigger_ids_lock = threading.Lock()
trigger_ids = set()
stage_commit_queue = queue.Queue()
capture_claims_lock = threading.Lock()
capture_claims = set()
trigger_watcher_ready = threading.Event()


class CameraWorker:
    """One selected physical input and its optional long-running process."""

    def __init__(self, info, mode, process=None):
        self.info = info
        self.mode = mode
        self.process = process
        self.stderr_tail = deque(maxlen=24)
        self.stderr_lock = threading.Lock()
        self.stderr_done = threading.Event()
        if process and process.stderr:
            threading.Thread(target=self._collect_stderr, daemon=True,
                             name=f"camera-stderr-{process.pid}").start()

    def _collect_stderr(self):
        """Drain libcamera diagnostics continuously so stderr cannot block it."""
        stream = self.process.stderr
        try:
            while True:
                raw_line = stream.readline()
                if not raw_line:
                    break
                line = raw_line.decode('utf-8', 'replace') if isinstance(raw_line, bytes) else raw_line
                line = line.strip()
                if line:
                    with self.stderr_lock:
                        self.stderr_tail.append(line)
        except (OSError, ValueError):
            pass
        finally:
            self.stderr_done.set()

    def diagnostics(self):
        with self.stderr_lock:
            return ' | '.join(self.stderr_tail)[-700:]

    @property
    def pid(self):
        return self.process.pid if self.process else 0

def watchdog():
    """Force a clean systemd restart if the camera orchestration loop ever wedges."""
    while True:
        time.sleep(2)
        if time.monotonic() - main_heartbeat > 45:
            try:
                write_status(available=False, ready=False, busy=False,
                             error="camera worker watchdog restarting", heartbeatEpoch=int(time.time()))
            except Exception:
                pass
            os._exit(70)

def write_status(**values):
    temporary = STATUS.with_suffix(".tmp")
    temporary.write_text(json.dumps(values, separators=(",", ":")))
    os.replace(temporary, STATUS)

def rpicam_env():
    return camera_runtime.rpicam_env()


def cleanup_stale_rpicam_processes():
    """Remove abandoned camera workers before opening a new CSI stream."""
    own_pid = os.getpid()
    targets = (RPICAM_VID, RPICAM_STILL)
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        pid = int(proc.name)
        if pid == own_pid:
            continue
        try:
            cmdline = (proc / 'cmdline').read_bytes().replace(b'\x00', b' ').decode('utf-8', 'ignore')
        except OSError:
            continue
        if not any(target in cmdline for target in targets):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except OSError:
            continue
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        alive = False
        for proc in Path('/proc').iterdir():
            if not proc.name.isdigit():
                continue
            try:
                cmdline = (proc / 'cmdline').read_bytes().replace(b'\x00', b' ').decode('utf-8', 'ignore')
            except OSError:
                continue
            if any(target in cmdline for target in targets):
                alive = True
                break
        if not alive:
            return
        time.sleep(0.05)
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        pid = int(proc.name)
        if pid == own_pid:
            continue
        try:
            cmdline = (proc / 'cmdline').read_bytes().replace(b'\x00', b' ').decode('utf-8', 'ignore')
        except OSError:
            continue
        if any(target in cmdline for target in targets):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

def start_camera():
    info = camera_catalog.choose()
    if not info:
        raise RuntimeError("No compatible camera input detected")
    for old in EVENTS.glob(".imx219-*.jpg"):
        old.unlink(missing_ok=True)
    if info["backend"] == "v4l2":
        # V4L2 stills are intentionally one-shot so USB cameras and capture
        # dongles that allow only one open handle remain hot-plug safe.
        return CameraWorker(info, "still")
    command = [
        RPICAM_STILL, "-n", "-t", "0", "-s", "--zsl", "--framerate", "5",
        "--camera", str(info["index"]), "--width", "1640", "--height", "1232",
        "--quality", "93", "--denoise", "cdn_hq", "--thumb", "none",
        "-o", str(CAPTURE_PATTERN),
    ]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env=rpicam_env())
    return CameraWorker(info, "still", process)

def worker_alive(camera):
    """Popen.poll can lag on camera zombies; verify the kernel process state too."""
    if not camera:
        return False
    if camera.process is None:
        return camera.info.get("backend") == "v4l2" and Path(camera.info["device"]).exists()
    process = camera.process
    with worker_state_lock:
        try:
            state = Path(f"/proc/{process.pid}/stat").read_text().split()[2]
            if state in ("Z", "X"):
                try:
                    pid, status = os.waitpid(process.pid, os.WNOHANG)
                    if pid:
                        process.returncode = os.waitstatus_to_exitcode(status)
                except (ChildProcessError, OSError):
                    pass
                return False
        except (FileNotFoundError, IndexError, OSError):
            return False
        return process.poll() is None

def stop_camera(camera):
    if camera and camera.process:
        preroll_ring.clear(owner=camera.process.pid)
    if camera and camera.process and worker_alive(camera):
        camera.process.terminate()
        try: camera.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            camera.process.kill()
            try: camera.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                raise RuntimeError("camera worker could not be stopped")

def video_settings():
    try:s=json.loads(Path('/var/lib/tcamera-hub/manual-controls.json').read_text())
    except (OSError,ValueError):s={}
    return camera_framing.video_settings(s, camera_catalog.choose())

def start_video():
    info = camera_catalog.choose()
    if not info:
        raise RuntimeError("No compatible camera input detected")
    if info["backend"] == "v4l2":
        mode = info.get("capture", {})
        width, height = int(mode.get("width", 1280)), int(mode.get("height", 720))
        plan = dict(width=width,height=height,targetFps=max(1,min(20,round(float(mode.get('fps',10) or 10)))),fullScene=False,sensorMode=None)
        command = ["/usr/bin/ffmpeg", "-hide_banner", "-loglevel", "error",
                   "-f", "v4l2"]
        pixel_format = str(mode.get("pixelFormat", "")).upper()
        if pixel_format in ("MJPG", "JPEG"):
            command.extend(["-input_format", "mjpeg"])
        command.extend(["-video_size", f"{width}x{height}", "-framerate",
                        str(max(1, min(20, round(float(mode.get('fps', 10) or 10))))),
                        "-i", info["device"], "-an", "-f", "image2pipe",
                        "-vcodec", "mjpeg", "-q:v", "5", "-"])
    else:
        v=video_settings()
        plan=camera_framing.plan_for(info,v)
        command = [
            RPICAM_VID, "-n", "-t", "0", "--codec", "mjpeg", "--inline",
            "--camera", str(info["index"]), "--width", str(plan['width']), "--height", str(plan['height']),
            "--framerate", str(plan['targetFps']), "--quality", str(v['jpeg_quality']), "--sharpness",str(v['sharpening']),"--denoise", "cdn_fast", "-o", "-",
        ]
        if plan['sensorMode']:
            command.extend(['--mode',plan['sensorMode'],'--roi','0,0,1,1'])
    process = subprocess.Popen(command, stdout=subprocess.PIPE,
                               stderr=(subprocess.PIPE if info["backend"] != "v4l2" else subprocess.DEVNULL),
                               env=(rpicam_env() if info["backend"] != "v4l2" else None))
    camera = CameraWorker(info, "continuous", process)
    camera.video_plan = plan
    if info.get('id'):
        preroll_ring.activate(info['id'], plan, owner=process.pid)
    else:
        # Older capture inventories can still stream; they cannot safely bind
        # a persistent pre-roll history to a physical camera identity.
        preroll_ring.clear()
    return camera


def valid_jpeg_bytes(body):
    return len(body) >= 1024 and body.startswith(b"\xff\xd8") and body.endswith(b"\xff\xd9")


def trigger_stage_paths(event_id):
    stem = EVENTS / f"{TRIGGER_STAGE_PREFIX}{int(event_id):010d}"
    return stem.with_suffix(".jpg"), stem.with_suffix(".json")


def atomic_bytes(path, body):
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    temporary.write_bytes(body)
    os.replace(temporary, path)


def atomic_json(path, payload):
    atomic_bytes(path, json.dumps(payload, separators=(",", ":")).encode())


def remember_frame(captured_epoch, frame):
    """Keep enough immutable HD history to survive a temporarily busy T-Camera."""
    cutoff = float(captured_epoch) - FRAME_HISTORY_SECONDS
    with live_lock:
        frame_history.append((float(captured_epoch), frame))
        while frame_history and frame_history[0][0] < cutoff:
            frame_history.popleft()


def historic_frame_for_epoch(target_epoch):
    """Return the first complete HD frame at/after an estimated trigger instant."""
    with live_lock:
        available = list(frame_history)
    if not available:
        return None
    after = [item for item in available if item[0] >= target_epoch]
    selected = min(after, key=lambda item: item[0]) if after else min(
        available, key=lambda item: abs(item[0] - target_epoch))
    if abs(selected[0] - target_epoch) > FRAME_HISTORY_SECONDS:
        return None
    return selected


def record_trigger_clock_offset(offset):
    """Learn the T-Camera-to-Pi timestamp offset from prompt exact events."""
    offset = float(offset)
    if not -2.0 <= offset <= 3.1:
        return
    with trigger_clock_lock:
        trigger_clock_offsets.append(offset)
        value = float(statistics.median(trigger_clock_offsets))
    try:
        atomic_json(EVENTS / ".trigger-clock-offset.json", {
            "offsetSeconds": value, "samples": len(trigger_clock_offsets),
            "updatedEpoch": time.time(),
        })
    except OSError:
        pass


def seed_trigger_clock_offset():
    """Restore clock calibration without delaying the trigger watcher at boot."""
    stored = read_json(EVENTS / ".trigger-clock-offset.json")
    candidates = []
    try:
        candidates.append(float(stored.get("offsetSeconds")))
    except (TypeError, ValueError):
        pass
    if not candidates:
        recent = sorted(EVENTS.glob("event-*.companion.json"),
                        key=lambda path: path.stat().st_mtime_ns, reverse=True)[:16]
        for path in recent:
            metadata = read_json(path)
            try:
                if (metadata.get("deadlineMet") is True
                        and abs(float(metadata.get("triggerToFrameMs", 99999))) <= 2000):
                    candidates.append(float(metadata["triggerObservedEpoch"])
                                      - float(metadata["eventEpoch"]))
            except (KeyError, TypeError, ValueError):
                continue
    with trigger_clock_lock:
        trigger_clock_offsets.clear()
        trigger_clock_offsets.extend(value for value in candidates
                                     if -2.0 <= value <= 3.1)


def trigger_clock_offset():
    with trigger_clock_lock:
        if trigger_clock_offsets:
            return float(statistics.median(trigger_clock_offsets))
    # T-Camera event timestamps have one-second resolution and have measured
    # approximately one second behind the Pi watcher on this hardware.
    return 1.0


def enqueue_trigger(event_id, observed_epoch=None):
    """Reserve the next physical-camera frame for one never-reused event ID."""
    event_id = int(event_id)
    if event_id <= 0:
        return False
    observed_epoch = float(observed_epoch or time.time())
    image_path, metadata_path = trigger_stage_paths(event_id)
    if valid_event_image(image_path) and read_json(metadata_path).get("event") == event_id:
        return False
    with trigger_ids_lock:
        if event_id in trigger_ids:
            return False
        trigger_ids.add(event_id)
    trigger_queue.put((event_id, observed_epoch))
    return True


def pending_camera_ids(previous_id, latest_id):
    """Return monotonic camera IDs that appeared since the previous hot poll."""
    if not previous_id or latest_id <= previous_id:
        return [latest_id]
    try:
        with urllib.request.urlopen(f"{CAMERA_BASE}/status", timeout=.7) as response:
            values = response.read().decode().strip().split(",")
        ids = sorted({int(value) for value in values[6:] if value.isdigit()})
        found = [event_id for event_id in ids if previous_id < event_id <= latest_id]
        return found or [latest_id]
    except Exception:
        return [latest_id]


def current_camera_ids():
    """Read the authoritative 32-slot ring without scanning permanent storage."""
    try:
        with urllib.request.urlopen(f"{CAMERA_BASE}/status", timeout=.7) as response:
            values = response.read().decode().strip().split(",")
        return sorted({int(value) for value in values[6:] if value.isdigit()})
    except Exception:
        return []


def trigger_watcher():
    """Watch the tiny event counter independently of archive/UI traffic."""
    previous_id = None
    while True:
        try:
            with urllib.request.urlopen(f"{CAMERA_BASE}/event", timeout=.6) as response:
                value = response.read(32).decode().strip()
            latest_id = int(value)
            if latest_id > 0:
                if previous_id is not None and latest_id != previous_id:
                    observed_epoch = time.time()
                    detected = pending_camera_ids(previous_id, latest_id)
                    print(f"trigger observed {previous_id}->{latest_id}: {detected}", flush=True)
                    for event_id in detected:
                        enqueue_trigger(event_id, observed_epoch)
                previous_id = latest_id
                if not trigger_watcher_ready.is_set():
                    print(f"trigger watcher synchronized at event {latest_id}", flush=True)
                    trigger_watcher_ready.set()
            time.sleep(TRIGGER_POLL_SECONDS)
        except Exception as error:
            if not trigger_watcher_ready.is_set():
                print(f"trigger watcher waiting: {str(error)[-160:]}", flush=True)
            time.sleep(.25)


def stage_trigger_frame(camera, frame, captured_epoch):
    """Durably bind the next complete stream frame to the oldest trigger."""
    try:
        event_id, observed_epoch = trigger_queue.get_nowait()
    except queue.Empty:
        return
    image_path, metadata_path = trigger_stage_paths(event_id)
    try:
        if not valid_jpeg_bytes(frame):
            raise ValueError("continuous camera returned an incomplete JPEG")
        with pipeline_cleanup.store_lock(EVENTS):
            if not pipeline_cleanup.trigger_current(EVENTS, observed_epoch):
                return
            atomic_bytes(image_path, frame)
            width, height = jpeg_dimensions(image_path)
            metadata = {
                "status": "captured",
                "event": event_id,
                "camera": camera.info["model"],
                "cameraId": camera.info["id"],
                "cameraBackend": camera.info["backend"],
                "cameraDevice": camera.info["device"],
                "width": width,
                "height": height,
                "jpegQuality": 88,
                "jpegBytes": image_path.stat().st_size,
                "triggerObservedEpoch": observed_epoch,
                "capturedEpoch": captured_epoch,
                "triggerToFrameMs": round((captured_epoch - observed_epoch) * 1000),
                "captureMode": "trigger-locked-continuous-frame",
            }
            atomic_json(metadata_path, metadata)
        print(f"trigger frame staged for event {event_id} in "
              f"{metadata['triggerToFrameMs']} ms", flush=True)
        stage_commit_queue.put(event_id)
    except Exception as error:
        print(f"trigger frame staging failed for event {event_id}: "
              f"{str(error)[-180:]}", flush=True)
        image_path.unlink(missing_ok=True)
        metadata_path.unlink(missing_ok=True)
    finally:
        with trigger_ids_lock:
            trigger_ids.discard(event_id)
        trigger_queue.task_done()


def read_video(camera):
    global latest_live_frame, latest_live_epoch, latest_live_plan
    buffer = bytearray()
    while worker_alive(camera):
        chunk = camera.process.stdout.read1(65536)
        if not chunk: break
        buffer.extend(chunk)
        while True:
            start = buffer.find(b"\xff\xd8")
            end = buffer.find(b"\xff\xd9", start + 2) if start >= 0 else -1
            if start < 0: buffer.clear(); break
            if end < 0:
                if start: del buffer[:start]
                break
            frame = bytes(buffer[start:end + 2]); del buffer[:end + 2]
            captured_epoch = time.time()
            with live_lock:
                if latest_live_plan != camera.video_plan:
                    live_frame_times.clear()
                latest_live_frame = frame
                latest_live_epoch = captured_epoch
                latest_live_plan = camera.video_plan
                live_frame_times.append(time.monotonic())
            remember_frame(captured_epoch, frame)
            preroll_ring.append(camera.process.pid, frame, captured_epoch)
            stage_trigger_frame(camera, frame, captured_epoch)

class LiveHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): return
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            # Mobile browsers routinely abandon a superseded preview request.
            # That is not a camera fault and must not flood the service journal.
            return
    def do_GET(self):
        global live_until
        if motion_preroll.serve(self, preroll_ring):
            return
        if self.path == '/recording.mkv':
            with live_lock:
                plan = dict(latest_live_plan)
                available = latest_live_frame is not None and time.time() - latest_live_epoch <= 2
            if not available:
                self.send_error(503, 'No fresh camera frame is available for recording')
                return
            recording_stream.serve_recording(self, 'http://127.0.0.1:8091/stream.mjpg', plan)
            return
        if self.path == '/stream-state':
            with live_lock:
                times=[t for t in live_frame_times if t>time.monotonic()-3]
                plan=dict(latest_live_plan);frame=latest_live_frame
            fps=(len(times)-1)/(times[-1]-times[0]) if len(times)>1 else 0
            if frame:
                try:plan['width'],plan['height']=jpeg_dimensions_bytes(frame)
                except ValueError:pass
                transport=recording_stream.recording_transport(plan)
                if transport:plan['recording']=transport
            body=json.dumps(dict(plan,fps=round(fps,1),preRoll=preroll_ring.capabilities())).encode()
            self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body);return
        if self.path == '/stream.mjpg':
            self.send_response(200);self.send_header('Content-Type','multipart/x-mixed-replace; boundary=frame');self.send_header('Cache-Control','no-store');self.end_headers()
            previous=0;last_sent=time.monotonic();self.connection.settimeout(5)
            try:
                while True:
                    with live_lock:
                        live_until=time.monotonic()+2.5;frame=latest_live_frame;stamp=latest_live_epoch
                    if frame and stamp!=previous:
                        previous=stamp;last_sent=time.monotonic()
                        self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '+str(len(frame)).encode()+b'\r\n\r\n'+frame+b'\r\n');self.wfile.flush()
                    elif time.monotonic()-last_sent>6:return
                    else:time.sleep(.005)
            except OSError:return
        if self.path != "/frame.jpg": self.send_error(404); return
        with live_lock: live_until = time.monotonic() + 2.5
        deadline = time.monotonic() + 2
        frame = None
        while time.monotonic() < deadline:
            with live_lock: frame = latest_live_frame
            if frame: break
            time.sleep(.05)
        if not frame: self.send_error(503); return
        self.send_response(200); self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(frame))); self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(frame)

def jpeg_dimensions(path):
    return jpeg_dimensions_bytes(path.read_bytes())

def jpeg_dimensions_bytes(data):
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF: index += 1; continue
        marker = data[index + 1]; index += 2
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7: continue
        length = int.from_bytes(data[index:index+2], "big")
        if length < 2:break
        if marker in (0xC0,0xC1,0xC2,0xC3,0xC5,0xC6,0xC7,0xC9,0xCA,0xCB,0xCD,0xCE,0xCF):
            return int.from_bytes(data[index+5:index+7], "big"), int.from_bytes(data[index+3:index+5], "big")
        index += length
    raise ValueError("JPEG dimensions unavailable")

def valid_event_image(path):
    try:
        if path.stat().st_size < 1024: return False
        with path.open("rb") as source:
            if source.read(2) != b"\xff\xd8": return False
            source.seek(-2, 2)
            return source.read(2) == b"\xff\xd9"
    except (OSError, ValueError):
        return False

def is_source_event(path):
    """Reject derived JPEGs even when an archive glob also matches them."""
    return bool(re.fullmatch(r"event-\d+\.jpg", path.name)) or bool(
        HISTORY_SOURCE_RE.fullmatch(path.name))

def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        return {}

def generation_signature(metadata):
    """Identity that survives clock skew and distinguishes recycled event IDs."""
    return [
        int(metadata.get("event", 0) or 0),
        int(metadata.get("archiveId", 0) or 0),
        int(metadata.get("epoch", 0) or 0),
        int(metadata.get("uptimeSeconds", 0) or 0),
        int(metadata.get("jpegBytes", 0) or 0),
        str(metadata.get("storageKey", "") or ""),
    ]

def urgent_event(marker):
    name = marker.name
    if not (name.startswith(".urgent-event-") and name.endswith(".json")):
        return None
    event = EVENTS / (name[len(".urgent-"):-len(".json")] + ".jpg")
    event_metadata = read_json(event.with_suffix(".json"))
    marker_metadata = read_json(marker)
    if (not event.exists() or not event_metadata or
            marker_metadata.get("eventSignature") != generation_signature(event_metadata)):
        marker.unlink(missing_ok=True)
        return None
    if job_resolved(event):
        marker.unlink(missing_ok=True)
        return None
    return event

def clear_urgent(event):
    marker = event.with_name(f".urgent-{event.stem}.json")
    marker_metadata = read_json(marker)
    if (marker_metadata.get("eventSignature") ==
            generation_signature(read_json(event.with_suffix(".json"))) and
            job_resolved(event)):
        marker.unlink(missing_ok=True)

def companion_complete(event):
    """A completed pair is the durable job receipt; no in-memory baseline is trusted."""
    companion = event.with_suffix(".companion.jpg")
    if not valid_event_image(companion):
        return False
    event_metadata = read_json(event.with_suffix(".json"))
    companion_metadata = read_json(event.with_suffix(".companion.json"))
    if not event_metadata or not companion_metadata:
        return False
    signature = companion_metadata.get("eventSignature")
    if signature is not None:
        return list(signature) == generation_signature(event_metadata)
    # Backward-compatible receipt for captures created before generation signatures.
    try:
        return abs(float(companion_metadata["eventEpoch"]) -
                   float(event_metadata["epoch"])) <= 0.001
    except (KeyError, TypeError, ValueError):
        return False


def companion_missed(event):
    """A missed receipt prevents dishonest late recapture and endless retries."""
    metadata = read_json(event.with_suffix(".companion.missed.json"))
    return bool(metadata and metadata.get("eventSignature") ==
                generation_signature(read_json(event.with_suffix(".json"))))


def job_resolved(event):
    return companion_complete(event) or companion_missed(event)

def capture_v4l2(camera):
    info = camera.info
    mode = info.get("capture", {})
    width, height = int(mode.get("width", 1280)), int(mode.get("height", 720))
    result = EVENTS / f".v4l2-{uuid.uuid4().hex}.jpg"
    command = ["/usr/bin/ffmpeg", "-hide_banner", "-loglevel", "error",
               "-f", "v4l2"]
    pixel_format = str(mode.get("pixelFormat", "")).upper()
    if pixel_format in ("MJPG", "JPEG"):
        command.extend(["-input_format", "mjpeg"])
    command.extend(["-video_size", f"{width}x{height}", "-i", info["device"],
                    "-frames:v", "1", "-q:v", "2", "-y", str(result)])
    try:
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=12, check=False)
        if completed.returncode:
            raise RuntimeError((completed.stderr or "V4L2 capture failed")[-300:])
        return result
    except Exception:
        result.unlink(missing_ok=True)
        raise


def record_missed_capture(event, event_metadata, reason):
    payload = {
        "status": "missed",
        "reason": reason,
        "event": int(event_metadata.get("event", 0) or 0),
        "eventEpoch": float(event_metadata.get("epoch", 0) or 0),
        "detectedEpoch": time.time(),
        "eventArchiveId": int(event_metadata.get("archiveId", 0) or 0),
        "eventStorageKey": str(event_metadata.get("storageKey", event.stem)),
        "eventSignature": generation_signature(event_metadata),
    }
    with pipeline_cleanup.store_lock(EVENTS):
        if (not event.is_file() or generation_signature(read_json(event.with_suffix(".json")))
                != generation_signature(event_metadata)):
            return False
        atomic_json(event.with_suffix(".companion.missed.json"), payload)
    print(f"trigger-time HD missed for {event.stem}: {reason}", flush=True)
    return False



def capture(camera, event):
    """Commit only the HD frame reserved at trigger time; never recapture late."""
    claim = str(event)
    with capture_claims_lock:
        if claim in capture_claims:
            return False
        capture_claims.add(claim)
    try:
        return _capture_reserved_frame(camera, event)
    finally:
        with capture_claims_lock:
            capture_claims.discard(claim)


def _capture_reserved_frame(camera, event):
    event_meta = event.with_suffix(".json")
    event_metadata = read_json(event_meta)
    event_id = int(event_metadata.get("event", 0) or 0)
    trigger_epoch = float(event_metadata.get("epoch", 0) or 0)
    if event_id <= 0:
        return record_missed_capture(event, event_metadata, "event identity unavailable")

    result, staged_metadata_path = trigger_stage_paths(event_id)
    # An archived gap can never be repaired by photographing the present.
    # Only a durable frame reserved when this event actually triggered is valid.
    if event.name.startswith("history-") and not valid_event_image(result):
        return record_missed_capture(
            event, event_metadata, "no trigger-time HD frame exists for this archived event")
    deadline = time.monotonic() + TRIGGER_FRAME_DEADLINE_SECONDS
    staged_metadata = {}
    while time.monotonic() < deadline:
        staged_metadata = read_json(staged_metadata_path)
        if (valid_event_image(result) and staged_metadata.get("status") == "captured"
                and int(staged_metadata.get("event", 0) or 0) == event_id):
            break
        time.sleep(.025)
    else:
        result.unlink(missing_ok=True)
        staged_metadata_path.unlink(missing_ok=True)
        return record_missed_capture(
            event, event_metadata,
            "no trigger-time HD frame was secured within two seconds",
        )

    captured = float(staged_metadata.get("capturedEpoch", result.stat().st_mtime))
    observed = float(staged_metadata.get("triggerObservedEpoch", captured))
    clock_offset = trigger_clock_offset()
    estimated_trigger = trigger_epoch + clock_offset if trigger_epoch else observed
    watcher_lag_ms = round((observed - estimated_trigger) * 1000)
    history_recovered = False
    # The T-Camera's single HTTP server can be busy transferring a JPEG while
    # its event counter changes.  The CSI/USB camera never stops recording, so
    # recover the already-captured frame instead of throwing the HD event away.
    if trigger_epoch and watcher_lag_ms > 650:
        historic = historic_frame_for_epoch(estimated_trigger)
        if historic is not None:
            captured, historic_body = historic
            with pipeline_cleanup.store_lock(EVENTS):
                if (not result.is_file() or not staged_metadata_path.is_file()
                        or not pipeline_cleanup.trigger_current(EVENTS, observed)):
                    return False
                atomic_bytes(result, historic_body)
            staged_metadata["capturedEpoch"] = captured
            staged_metadata["jpegBytes"] = len(historic_body)
            history_recovered = True
            print(f"trigger frame recovered from {watcher_lag_ms} ms rolling history "
                  f"for event {event_id}", flush=True)

    if history_recovered:
        frame_delay_ms = round((captured - estimated_trigger) * 1000)
    else:
        frame_delay_ms = round((captured - observed) * 1000)
    deadline_met = (-150 <= frame_delay_ms
                    <= round(TRIGGER_FRAME_DEADLINE_SECONDS * 1000))
    raw_offset = observed - trigger_epoch if trigger_epoch else None
    if trigger_epoch and watcher_lag_ms <= 650 and deadline_met:
        record_trigger_clock_offset(raw_offset)

    width = int(staged_metadata.get("width", 0) or 0)
    height = int(staged_metadata.get("height", 0) or 0)
    if width <= 0 or height <= 0:
        width, height = jpeg_dimensions(result)
    camera_info = camera.info if camera else {}
    metadata = {
        "camera": staged_metadata.get("camera", camera_info.get("model", "Companion camera")),
        "cameraId": staged_metadata.get("cameraId", camera_info.get("id", "unknown")),
        "cameraBackend": staged_metadata.get("cameraBackend", camera_info.get("backend", "unknown")),
        "cameraDevice": staged_metadata.get("cameraDevice", camera_info.get("device", "unknown")),
        "width": width, "height": height,
        "rotation": "sensor native (0 degrees)",
        "jpegQuality": int(staged_metadata.get("jpegQuality", 90) or 90),
        "jpegBytes": result.stat().st_size,
        "capturedEpoch": captured, "requestLatencyMs": frame_delay_ms,
        "eventEpoch": trigger_epoch,
        "triggerDelayMs": round((captured-trigger_epoch)*1000) if trigger_epoch else None,
        "triggerObservedEpoch": observed,
        "triggerToFrameMs": frame_delay_ms,
        "watcherLagMs": watcher_lag_ms,
        "estimatedTriggerEpoch": estimated_trigger,
        "triggerClockOffsetSeconds": clock_offset,
        "historyRecovered": history_recovered,
        "captureMode": ("trigger-buffer-recovered" if history_recovered
                        else "trigger-locked-continuous-frame"),
        "deadlineMs": round(TRIGGER_FRAME_DEADLINE_SECONDS * 1000),
        "deadlineMet": deadline_met,
        "eventArchiveId": int(event_metadata.get("archiveId", 0) or 0),
        "eventStorageKey": str(event_metadata.get("storageKey", event.stem)),
        "eventSignature": generation_signature(event_metadata),
    }
    destination = event.with_suffix(".companion.jpg")
    metadata_path = event.with_suffix(".companion.json")
    metadata_temp = event.with_suffix(".companion.json.tmp")
    with pipeline_cleanup.store_lock(EVENTS):
        if (not event.is_file() or not result.is_file() or not staged_metadata_path.is_file()
                or generation_signature(read_json(event_meta)) != generation_signature(event_metadata)
                or not pipeline_cleanup.trigger_current(EVENTS, observed)):
            return False
        metadata_temp.write_text(json.dumps(metadata, separators=(",", ":")))
        os.replace(result, destination)
        os.replace(metadata_temp, metadata_path)
        staged_metadata_path.unlink(missing_ok=True)
        event.with_suffix(".companion.missed.json").unlink(missing_ok=True)
    return True




def trigger_commit_worker():
    """Pair staged exposures without waiting behind analysis or archive repair."""
    # Crash recovery uses direct lookups for the T-Camera's authoritative ring
    # IDs in main(); never scan a gallery that may contain tens of thousands
    # of files while the hot watcher is starting.
    while True:
        event_id = stage_commit_queue.get()
        event = EVENTS / f"event-{int(event_id):06d}.jpg"
        deadline = time.monotonic() + 15
        try:
            while time.monotonic() < deadline:
                metadata = read_json(event.with_suffix(".json"))
                if (valid_event_image(event)
                        and int(metadata.get("event", 0) or 0) == int(event_id)):
                    committed = capture(None, event)
                    clear_urgent(event)
                    if committed or companion_complete(event):
                        print(f"trigger frame paired with event {event_id}", flush=True)
                    break
                time.sleep(.05)
        finally:
            stage_commit_queue.task_done()

def status_for(camera, **values):
    values.setdefault("heartbeatEpoch", int(time.time()))
    values.setdefault("workerPid", camera.pid if camera else 0)
    values.setdefault("mode", camera.mode if camera else "offline")
    values.setdefault("camera", camera.info if camera else None)
    write_status(**values)


def start_for_mode(mode):
    # One continuously warm stream serves both trigger capture and live view.
    # Reopening the camera per event is what caused stale burst captures.
    camera = start_video()
    threading.Thread(target=read_video, args=(camera,), daemon=True,
                     name="camera-continuous-reader").start()
    return camera


def choose_pending(pending, visible_streak, fairness_interval=5,
                   archive_allowed=True, urgent_paths=None):
    """Choose one durable HD job without starving the live UI or archive.

    Current-ring events are user-visible, so the newest one normally wins.
    After a bounded number of visible captures, the oldest archived gap gets a
    repair slot.  Files on disk remain the source of truth; this scheduler can
    be restarted at any time without losing work.
    """
    urgent_paths = urgent_paths or set()
    urgent = [item for item in pending if item[1] in urgent_paths]
    if urgent:
        return max(urgent, key=lambda item: item[0]), visible_streak + 1
    visible = [item for item in pending if item[1].name.startswith("event-")]
    archived = [item for item in pending if item[1].name.startswith("history-")]
    if archived and archive_allowed and (not visible or visible_streak >= fairness_interval):
        return min(archived, key=lambda item: item[0]), 0
    if not visible:
        return None, visible_streak
    selected = max(visible, key=lambda item: item[0])
    return selected, visible_streak + (1 if visible else 0)


STANDALONE = os.environ.get("TCAMERA_STANDALONE") == "1"

def main():
    global latest_live_frame, main_heartbeat
    EVENTS.mkdir(parents=True, exist_ok=True)
    cleanup_stale_rpicam_processes()
    if not STANDALONE:
        seed_trigger_clock_offset()
    camera = None
    mode = "continuous"
    retries = {}
    queued = set()
    last_current_scan = 0.0
    captures_since_history = 0
    server = ThreadingHTTPServer(("127.0.0.1", 8091), LiveHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True, name="camera-live-http").start()
    threading.Thread(target=watchdog, daemon=True, name="camera-watchdog").start()
    if not STANDALONE:
        threading.Thread(target=trigger_watcher, daemon=True, name="trigger-hot-watcher").start()
        threading.Thread(target=trigger_commit_worker, daemon=True,
                         name="trigger-frame-committer").start()
    status_for(None, available=False, ready=False, busy=False, error="discovering cameras")
    last_status = 0.0
    active_configured = camera_catalog.configured_id()
    try:
        while True:
            main_heartbeat = time.monotonic()
            # Camera Settings writes a tiny selection file. Watching that file
            # is instant and never probes/reopens a healthy CSI camera.
            configured = camera_catalog.configured_id()
            if camera and configured != active_configured:
                stop_camera(camera)
                camera = None
                latest_live_frame = None
            active_configured = configured

            if camera is None:
                mode = "continuous"
                try:
                    camera = start_for_mode(mode)
                    active_configured = camera_catalog.configured_id()
                    status_for(camera, available=True, ready=False, busy=False, error="warming")
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with live_lock:
                            warmed = latest_live_frame is not None
                        if warmed:
                            break
                        if not worker_alive(camera):
                            detail = camera_framing.startup_failure_message(
                                camera.info, "Continuous camera exited while warming",
                                camera.diagnostics())
                            raise RuntimeError(detail)
                        time.sleep(.05)
                    if not warmed:
                        detail = camera_framing.startup_failure_message(
                            camera.info, "Continuous camera did not produce a frame",
                            camera.diagnostics())
                        raise RuntimeError(detail)
                    if not STANDALONE and not trigger_watcher_ready.wait(timeout=3):
                        raise RuntimeError("trigger watcher did not synchronize")
                except Exception as error:
                    try:
                        stop_camera(camera)
                    except Exception:
                        cleanup_stale_rpicam_processes()
                    camera = None
                    latest_live_frame = None
                    status_for(None, available=False, ready=False, busy=False,
                               error=f"waiting for camera: {str(error)[-180:]}")
                    time.sleep(2)
                    continue

            selected_video=video_settings()
            if 'applied_video' not in locals():applied_video=selected_video
            if selected_video!=applied_video:
                stop_camera(camera);camera=None;latest_live_frame=None;applied_video=selected_video
                continue
            if not worker_alive(camera):
                status_for(camera, available=False, ready=False, busy=False,
                           error="camera worker restarting")
                try: stop_camera(camera)
                except Exception: pass
                camera = None
                latest_live_frame = None
                time.sleep(1)
                continue

            if time.monotonic() - last_status >= 2:
                status_for(camera, available=True, ready=True, busy=False, error="")
                last_status = time.monotonic()

            if STANDALONE:
                time.sleep(.1)
                continue

            # Current ring events are reconciled on every pass for low latency.
            # Permanent history is deliberately never recaptured: photographing
            # the present cannot honestly repair an HD exposure missed in the
            # past. Exact trigger-stage files are recovered separately above.
            now = time.monotonic()
            candidates = []
            urgent_paths = set()
            if now - last_current_scan >= 1.0:
                for event_id in current_camera_ids():
                    event = EVENTS / f"event-{event_id:06d}.jpg"
                    marker = EVENTS / f".urgent-event-{event_id:06d}.json"
                    if marker.is_file():
                        urgent = urgent_event(marker)
                        if urgent is not None:
                            urgent_paths.add(urgent)
                    candidates.append(event)
                last_current_scan = now

            for path in candidates:
                try:
                    if not is_source_event(path) or not valid_event_image(path) or job_resolved(path):
                        retries.pop(path, None)
                        queued.discard(path)
                        continue
                    queued.add(path)
                except FileNotFoundError:
                    queued.discard(path)

            pending = []
            for path in list(queued):
                try:
                    if not path.exists() or job_resolved(path):
                        queued.discard(path)
                        retries.pop(path, None)
                        continue
                    attempt, next_attempt = retries.get(path, (0, 0.0))
                    if time.monotonic() < next_attempt:
                        continue
                    metadata = read_json(path.with_suffix(".json"))
                    order = int(metadata.get("archiveId", 0) or 0) or path.stat().st_mtime_ns
                    pending.append((order, path, attempt))
                except FileNotFoundError:
                    pass
            if pending:
                selected_job, captures_since_history = choose_pending(
                    pending, captures_since_history,
                    archive_allowed=False,
                    urgent_paths=urgent_paths,
                )
                if selected_job is None:
                    time.sleep(.1)
                    continue
                _, event, attempt = selected_job
                if not event.exists():
                    continue
                status_for(camera, available=True, ready=True, busy=True, error="",
                           event=event.stem, pending=len(pending), retry=attempt)
                try:
                    capture(camera, event)
                    clear_urgent(event)
                    retries.pop(event, None)
                    queued.discard(event)
                except Exception as error:
                    attempt += 1
                    delay = min(30.0, 0.75 * (2 ** min(attempt, 6)))
                    retries[event] = (attempt, time.monotonic() + delay)
                    status_for(camera, available=True, ready=False, busy=False,
                               error=f"{event.stem}: {str(error)[-160:]}", event=event.stem,
                               pending=len(pending), retry=attempt,
                               nextRetrySeconds=round(delay, 1))
                    try: stop_camera(camera)
                    except Exception: pass
                    camera = None
                    mode = "continuous"
                    time.sleep(1)
                    continue
                status_for(camera, available=bool(camera), ready=bool(camera), busy=False,
                           error="" if camera else "camera restarting", event=event.stem,
                           pending=max(0, len(pending)-1), retry=0)
            time.sleep(.3)
    except Exception as error:
        status_for(camera, available=False, ready=False, busy=False, error=str(error)[-240:])
        raise
    finally:
        server.shutdown()
        try: stop_camera(camera)
        except Exception: pass

if __name__ == "__main__":
    main()
