#!/usr/bin/env python3
import io
import json
import os
import queue
import re
import signal
import shutil
import statistics
import subprocess
import threading
import time
import uuid
import urllib.request
from collections import deque
from contextlib import contextmanager
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import camera_catalog
import camera_output
import native_video
import native_capture_worker
from motion_evidence import compare_luma

try:
    import fcntl
except ImportError:  # Windows-side validation never executes the appliance lock.
    fcntl = None

try:
    from PIL import Image
except ImportError:  # Keep the worker usable on deliberately minimal images.
    Image = None

EVENTS = Path(os.environ.get("TCAMERA_EVENTS", "/var/lib/tcamera-hub/events"))
VIEW_SETTINGS = EVENTS.parent / "view-settings.json"
TUNING_ROOT = Path("/usr/share/libcamera/ipa/rpi/vc4")
STATUS = EVENTS / ".companion-status.json"
EVENT_STORE_LOCK = EVENTS / ".event-store.lock"
SCENE_STATE = EVENTS / ".scene-motion-state.json"
CAPTURE_PATTERN = EVENTS / ".imx219-%06d.jpg"
EVENT_PATTERN = "event-*.jpg"
HISTORY_PATTERN = "history-*.jpg"
HISTORY_SOURCE_RE = re.compile(r"^history-\d{9}-\d+-\d{10}\.jpg$")
URGENT_PATTERN = ".urgent-event-*.json"
try:
    EVENT_MIN_FREE_BYTES = max(
        512 * 1024**2,
        min(16 * 1024**3, int(os.environ.get("TCAMERA_EVENT_MIN_FREE_BYTES", 3 * 1024**3))),
    )
except (TypeError, ValueError):
    EVENT_MIN_FREE_BYTES = 3 * 1024**3
CAMERA_BASE = os.environ["TCAMERA_URL"].rstrip("/")
TRIGGER_POLL_SECONDS = 0.10
TRIGGER_FRAME_DEADLINE_SECONDS = 2.0
TRIGGER_STAGE_PREFIX = ".trigger-frame-"
FRAME_HISTORY_SECONDS = 12.0
FRAME_HISTORY_MAX = 96
live_lock = threading.Lock()
live_until = 0.0
latest_live_frame = None
latest_live_epoch = 0.0
latest_frame_luma = None
frame_history = deque(maxlen=FRAME_HISTORY_MAX)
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
scene_reference = None
scene_reference_frame = None
scene_reference_reduced = False
scene_frame_counter = 0
scene_sample_sequence = 0
scene_run_id = uuid.uuid4().hex
scene_reference_epoch = 0.0
scene_warm_until = 0.0
scene_frames = deque(maxlen=8)
NATIVE_VIDEO = native_video.NativeVideo()


class CameraWorker:
    """One selected physical input and its optional long-running process."""

    def __init__(self, info, mode, process=None, infrared=None):
        self.info = info
        self.mode = mode
        self.process = process
        self.infrared = infrared or {"mode": "disabled", "tuningFile": ""}

    @property
    def pid(self):
        return self.process.pid if self.process else 0


def infrared_runtime(camera):
    """Return safe runtime arguments for one persisted camera profile.

    IR-cut switching on supported OV5647 boards is performed by the camera's
    onboard light sensor. CSI cannot identify the vendor PCB, but when the
    user has enabled hardware-auto for this exact camera we can select the
    matching Raspberry Pi NoIR ISP tuning without affecting any other camera.
    """
    mode = "disabled"
    try:
        document = json.loads(VIEW_SETTINGS.read_text())
        profiles = document.get("profiles", {})
        profile = profiles.get(str(camera.get("id", "")), {})
        mode = str(profile.get("infraredMode", "disabled"))
    except (OSError, ValueError, TypeError):
        pass
    result = {"mode": mode, "tuningFile": "", "arguments": []}
    if mode != "hardware-auto" or camera.get("backend") != "libcamera":
        return result
    model = re.sub(r"[^a-z0-9_]+", "", str(camera.get("model", "")).lower())
    candidate = TUNING_ROOT / f"{model}_noir.json"
    if candidate.is_file():
        result["tuningFile"] = str(candidate)
        result["arguments"] = ["--tuning-file", str(candidate)]
    return result


@lru_cache(maxsize=1)
def jpeg_luma_sample(frame, reduced=False):
    """Cache exact JPEG bytes and decode mode; active motion stays full precision."""
    with Image.open(io.BytesIO(frame)) as source:
        if reduced:
            source.draft("L", (32, 24))
        return tuple(source.convert("L").resize((32, 24)).getdata())


def jpeg_mean_luma(frame):
    """Measure darkness cheaply; return None when Pillow is unavailable."""
    if Image is None:
        return None
    try:
        standby = not scene_analysis_required(read_json(EVENTS.parent / "alert-settings.json"))
    except Exception:
        standby = False  # Unknown controls keep the exact full-precision path.
    try:
        sample = jpeg_luma_sample(bytes(frame), True) if standby else jpeg_luma_sample(bytes(frame))
        return round(sum(sample) / (32 * 24), 2)
    except Exception:
        return None


def scene_analysis_required(settings):
    """Only explicit disabled controls permit the diagnostic-only cadence."""
    try:
        state = read_json(EVENTS.parent / "local-control-state.json")
    except Exception:
        return True
    if not isinstance(state, dict) or not isinstance(settings, dict):
        return True
    flags = (state.get("armed"), settings.get("enabled"), settings.get("motionEnabled"))
    if any(type(flag) is not bool for flag in flags):
        return True  # Unknown controls must never reduce motion sampling.
    return all(flags)


def update_scene_motion(frame, captured_epoch, camera):
    """Publish a tiny frame-difference sample without competing for the camera.

    This runs inside the one process that already owns the warm camera stream.
    The hub consumes only the small JSON result, so motion fallback never opens
    a second camera handle or delays T-Camera trigger capture.
    """
    global scene_reference, scene_frame_counter, scene_sample_sequence, scene_reference_epoch
    global scene_reference_frame, scene_reference_reduced
    scene_frame_counter += 1
    settings = {}
    try:
        settings = read_json(EVENTS.parent / "alert-settings.json")
        stride = max(1, min(30, int(settings.get("motionSampleFrames", 3))))
        pixel_delta = max(4, min(96, int(settings.get("motionPixelDelta", 24))))
    except Exception:
        stride, pixel_delta = 3, 24
    required = scene_analysis_required(settings)
    if not required:
        # Keep source availability and exact-frame evidence fresh, sharing only
        # the darkness samples already decoded by read_video (first/every sixth).
        stride = 6
    if scene_frame_counter % stride and (required or scene_frame_counter != 1):
        return
    scene_sample_sequence += 1
    payload = {
        "available": False, "heartbeatEpoch": time.time(),
        "sampleEpoch": float(captured_epoch), "sampleSequence": scene_sample_sequence,
        "changedPercent": 0.0, "pixelDelta": pixel_delta,
        "sampleFrames": stride, "cameraId": str(camera.info.get("id", "")),
        "cameraLabel": str(camera.info.get("label") or camera.info.get("model") or "Pi camera"),
    }
    if Image is None:
        payload["error"] = "Pillow is unavailable"
        atomic_json(SCENE_STATE, payload)
        return
    try:
        raw = bytes(frame)
        sample = jpeg_luma_sample(raw, True) if not required else jpeg_luma_sample(raw)
        previous = scene_reference
        if required and previous is not None and scene_reference_reduced:
            # A diagnostic-only sample must never become active motion evidence.
            # Restore the prior exact JPEG at full precision once on rearming.
            previous = jpeg_luma_sample(scene_reference_frame) if scene_reference_frame is not None else None
        before_epoch = scene_reference_epoch
        scene_reference = sample
        scene_reference_epoch = captured_epoch
        scene_reference_frame = raw
        scene_reference_reduced = not required
        evidence = compare_luma(previous, sample, 32, 24, pixel_delta)
        if evidence is not None:
            evidence.update(beforeEpoch=before_epoch, afterEpoch=captured_epoch,
                            cameraId=payload["cameraId"], sampleSequence=scene_sample_sequence,
                            sampleToken=scene_run_id + "-" + str(scene_sample_sequence),
                            rotation=0)
        warm = time.monotonic() >= scene_warm_until and evidence is not None
        # Keep the exact trigger sample available, not a later substitute frame.
        with live_lock:
            scene_frames.append((scene_run_id + "-" + str(scene_sample_sequence), captured_epoch, frame))
        payload.update(available=warm,
                       changedPercent=evidence["changedPercent"] if warm else 0.0,
                       evidence=evidence if warm else None,
                       error="" if warm else "Exposure settling after camera start")
    except Exception as error:
        payload["error"] = str(error)[-180:]
    atomic_json(SCENE_STATE, payload)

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
    infrared = infrared_runtime(info)
    command = [
        "/usr/bin/rpicam-still", "-n", "-t", "0", "-s", "--zsl", "--framerate", "5",
        "--camera", str(info["index"]), "--width", "1640", "--height", "1232",
        "--quality", "93", "--denoise", "cdn_hq", "--thumb", "none",
        *infrared["arguments"],
        "-o", str(CAPTURE_PATTERN),
    ]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return CameraWorker(info, "still", process, infrared)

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
    if camera and camera.process and worker_alive(camera):
        camera.process.terminate()
        try: camera.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            camera.process.kill()
            try: camera.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                raise RuntimeError("camera worker could not be stopped")
    if camera and getattr(camera, 'native_owner', False):
        NATIVE_VIDEO.encoded.invalidate(getattr(camera, 'native_generation', ''))
        stream = getattr(camera, 'h264_stream', None)
        if stream:
            try: stream.close()
            except OSError: pass

def start_video():
    info = camera_catalog.choose()
    if not info:
        raise RuntimeError("No compatible camera input detected")
    if info["backend"] == "v4l2":
        mode = info.get("capture", {})
        width, height = int(mode.get("width", 1280)), int(mode.get("height", 720))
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
        infrared = infrared_runtime(info)
        output = camera_output.profile(info)
        if native_capture_worker.feature_enabled(info, output):
            try:
                process, stream = native_capture_worker.launch(info, output, infrared['tuningFile'])
                camera = CameraWorker(info, 'continuous', process, infrared)
                camera.output_profile = output
                camera.native_owner = True
                camera.h264_stream = stream
                return camera
            except (OSError, ValueError):
                failed = CameraWorker(info, 'continuous')
                failed.native_owner = True
                failed.output_profile = output
                native_capture_worker.mark_failed(failed)
        command = [
            "/usr/bin/rpicam-vid", "-n", "-t", "0", "--codec", "mjpeg", "--inline",
            "--camera", str(info["index"]), "--width", str(output["width"]), "--height", str(output["height"]),
            "--framerate", str(output["fps"]), "--quality", "88", "--denoise", "cdn_hq",
            *infrared["arguments"], "-o", "-",
        ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    camera = CameraWorker(info, "continuous", process,
                          infrared if info["backend"] == "libcamera" else None)
    camera.output_profile = output if info["backend"] == "libcamera" else None
    return camera


def valid_jpeg_bytes(body):
    return len(body) >= 1024 and body.startswith(b"\xff\xd8") and body.endswith(b"\xff\xd9")


def trigger_stage_paths(event_id, token=None):
    """Return an immutable staging location for one physical trigger.

    Event IDs are camera-ring slots and can be reused after reboot or wrap.
    The token keeps two physical triggers from ever sharing a staged frame.
    """
    suffix = f"-{token}" if token else ""
    stem = EVENTS / f"{TRIGGER_STAGE_PREFIX}{int(event_id):010d}{suffix}"
    return stem.with_suffix(".jpg"), stem.with_suffix(".json")


@contextmanager
def event_store_lock():
    """Serialize generation commits with the separate hub process."""
    EVENTS.mkdir(parents=True, exist_ok=True)
    with EVENT_STORE_LOCK.open("a+b") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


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
    token = f"{time.time_ns():019d}-{uuid.uuid4().hex[:8]}"
    with trigger_ids_lock:
        if event_id in trigger_ids:
            return False
        trigger_ids.add(event_id)
    trigger_queue.put((event_id, observed_epoch, token))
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
    last_wait_log = 0.0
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
            # Missing T-Camera hardware is a normal standalone configuration.
            # Keep hot-plug discovery responsive without flooding journald or
            # wasting a CPU core on a route that does not currently exist.
            if (not trigger_watcher_ready.is_set()
                    and time.monotonic() - last_wait_log >= 30):
                print(f"trigger watcher waiting: {str(error)[-160:]}", flush=True)
                last_wait_log = time.monotonic()
            time.sleep(1.0)


def stage_trigger_frame(camera, frame, captured_epoch):
    """Durably bind the next complete stream frame to the oldest trigger."""
    try:
        event_id, observed_epoch, token = trigger_queue.get_nowait()
    except queue.Empty:
        return
    image_path, metadata_path = trigger_stage_paths(event_id, token)
    try:
        if not valid_jpeg_bytes(frame):
            raise ValueError("continuous camera returned an incomplete JPEG")
        free = shutil.disk_usage(EVENTS).free
        if free < EVENT_MIN_FREE_BYTES:
            raise OSError(
                f"event staging paused to protect system storage ({free // 1024**2} MiB free; "
                f"{EVENT_MIN_FREE_BYTES // 1024**2} MiB reserved)"
            )
        with event_store_lock():
            # A queue item can outlive an explicit archive purge. Do not
            # recreate its trigger frame after the owning event has been removed.
            event = EVENTS / f"event-{int(event_id):06d}.jpg"
            if not event.is_file() or not event.with_suffix(".json").is_file():
                return
            atomic_bytes(image_path, frame)
            width, height = jpeg_dimensions(image_path)
            mean_luma = jpeg_mean_luma(frame)
            metadata = {
                "status": "captured",
                "event": event_id,
                "triggerToken": token,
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
                "infraredMode": camera.infrared.get("mode", "disabled"),
                "infraredTuningFile": camera.infrared.get("tuningFile", ""),
                "meanLuma": mean_luma,
                "lowLight": mean_luma is not None and mean_luma < 5.0,
            }
            atomic_json(metadata_path, metadata)
        print(f"trigger frame staged for event {event_id} in "
              f"{metadata['triggerToFrameMs']} ms", flush=True)
        stage_commit_queue.put((event_id, token))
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
    global latest_live_frame, latest_live_epoch, latest_frame_luma
    global scene_reference, scene_frame_counter, scene_warm_until
    scene_reference = None
    scene_frame_counter = 0
    scene_warm_until = time.monotonic() + 3.0
    buffer = bytearray()
    frame_number = 0
    while worker_alive(camera):
        chunk = camera.process.stdout.read(65536)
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
            frame_number += 1
            if frame_number == 1 or frame_number % 6 == 0:
                measured = jpeg_mean_luma(frame)
                if measured is not None:
                    latest_frame_luma = measured
            with live_lock:
                latest_live_frame = frame
                latest_live_epoch = captured_epoch
            remember_frame(captured_epoch, frame)
            stage_trigger_frame(camera, frame, captured_epoch)
            # Trigger-time HD staging always precedes motion/diagnostic work.
            update_scene_motion(frame, captured_epoch, camera)
            NATIVE_VIDEO.publish(frame, getattr(camera, 'native_generation', ''))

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
        if self.path == '/stream-state':
            state = NATIVE_VIDEO.state()
            if state is None:
                self.send_error(503, 'No fresh native camera stream')
                return
            body = json.dumps(state, separators=(',', ':')).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == '/stream.mjpg':
            NATIVE_VIDEO.serve_mjpeg(self)
            return
        if self.path == '/live.mp4':
            NATIVE_VIDEO.preview.serve(self)
            return
        if self.path.split('?', 1)[0] == '/live.h264':
            from urllib.parse import parse_qs, urlsplit
            query = parse_qs(urlsplit(self.path).query)
            if (set(query) - {'cameraId', 'captureGeneration'} or any(len(v) != 1 for v in query.values())):
                self.send_error(400, 'Invalid encoded preview identity'); return
            NATIVE_VIDEO.encoded.serve(self, NATIVE_VIDEO.state(), query.get('cameraId', [''])[0],
                                      query.get('captureGeneration', [''])[0])
            return
        if self.path == '/recording.mkv':
            with camera_output.recording():
                NATIVE_VIDEO.serve_recording(self)
            return
        if self.path.startswith("/scene-frame.jpg?sample="):
            try:
                sequence = self.path.split("=", 1)[1]
                if not re.fullmatch(r"[0-9a-f]{32}-[0-9]+", sequence):
                    raise ValueError("Invalid sample token")
                with live_lock:
                    match = next((entry for entry in scene_frames if entry[0] == sequence), None)
                if match is None or time.time() - match[1] > 10:
                    self.send_error(410, "Exact motion sample expired; no later image substituted")
                    return
                frame = match[2]
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(frame)
            except ValueError:
                self.send_error(400)
            return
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
    data = path.read_bytes()
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF: index += 1; continue
        marker = data[index + 1]; index += 2
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7: continue
        length = int.from_bytes(data[index:index+2], "big")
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


def camera_generation_signature(metadata):
    """Identity supplied by the T-Camera before Pi archive fields are added."""
    return [
        int(metadata.get("event", 0) or 0),
        int(metadata.get("epoch", 0) or 0),
        int(metadata.get("uptimeSeconds", 0) or 0),
        int(metadata.get("jpegBytes", 0) or 0),
    ]


def bind_stage_generation(event_id, token, deadline):
    """Bind a reserved HD frame to the authoritative remote generation.

    This runs after the HD exposure is already safe on disk, so a slow metadata
    endpoint can never delay the physical capture. The binding prevents an old
    local file that happens to use the same ring-slot ID from consuming it.
    """
    image_path, metadata_path = trigger_stage_paths(event_id, token)
    event = EVENTS / f"event-{int(event_id):06d}.jpg"
    last_error = None
    while time.monotonic() < deadline:
        if (not event.is_file() or not event.with_suffix(".json").is_file()
                or not image_path.is_file() or not metadata_path.is_file()):
            return {}
        staged = read_json(metadata_path)
        if not valid_event_image(image_path) or not staged:
            time.sleep(.025)
            continue
        if staged.get("sourceGeneration"):
            return staged
        try:
            with urllib.request.urlopen(
                    f"{CAMERA_BASE}/meta?id={int(event_id)}", timeout=.7) as response:
                remote = json.loads(response.read())
            if (int(remote.get("event", 0) or 0) != int(event_id)
                    or int(remote.get("epoch", 0) or 0) <= 0
                    or int(remote.get("jpegBytes", 0) or 0) <= 0):
                raise ValueError("T-Camera generation metadata is not committed yet")
            observed = float(staged.get("triggerObservedEpoch", 0) or 0)
            estimated = float(remote.get("epoch", 0) or 0) + trigger_clock_offset()
            if observed and abs(observed - estimated) > FRAME_HISTORY_SECONDS + 3:
                raise ValueError("event slot now belongs to a different trigger generation")
            staged["sourceGeneration"] = camera_generation_signature(remote)
            staged["sourceEpoch"] = int(remote.get("epoch", 0) or 0)
            with event_store_lock():
                if (not event.is_file() or not event.with_suffix(".json").is_file()
                        or not image_path.is_file() or not metadata_path.is_file()):
                    return {}
                atomic_json(metadata_path, staged)
            return staged
        except Exception as error:
            last_error = error
            time.sleep(.05)
    print(f"trigger generation binding delayed for event {event_id}: "
          f"{str(last_error or 'metadata unavailable')[-180:]}", flush=True)
    return {}


def matching_stage(event_metadata, token=None):
    """Return only a reserved frame belonging to this exact camera generation."""
    event_id = int(event_metadata.get("event", 0) or 0)
    expected = camera_generation_signature(event_metadata)
    candidates = []
    if token:
        candidates.append(trigger_stage_paths(event_id, token))
    else:
        for metadata_path in EVENTS.glob(
                f"{TRIGGER_STAGE_PREFIX}{event_id:010d}-*.json"):
            candidates.append((metadata_path.with_suffix(".jpg"), metadata_path))
        # Read pre-upgrade staging files during a rolling deployment.
        candidates.append(trigger_stage_paths(event_id))
    def modified(pair):
        try:
            return pair[1].stat().st_mtime_ns
        except OSError:
            return 0
    for image_path, metadata_path in sorted(candidates, key=modified):
        staged = read_json(metadata_path)
        if (valid_event_image(image_path)
                and staged.get("status") == "captured"
                and int(staged.get("event", 0) or 0) == event_id
                and list(staged.get("sourceGeneration") or []) == expected):
            return image_path, metadata_path, staged
    return None


def generation_stage_pending(event_metadata):
    """Return True while a recent reserved frame is still being identified."""
    event_id = int(event_metadata.get("event", 0) or 0)
    expected = camera_generation_signature(event_metadata)
    estimated = float(event_metadata.get("epoch", 0) or 0) + trigger_clock_offset()
    for metadata_path in EVENTS.glob(
            f"{TRIGGER_STAGE_PREFIX}{event_id:010d}-*.json"):
        staged = read_json(metadata_path)
        image_path = metadata_path.with_suffix(".jpg")
        if not valid_event_image(image_path):
            continue
        source = list(staged.get("sourceGeneration") or [])
        if source == expected:
            return True
        observed = float(staged.get("triggerObservedEpoch", 0) or 0)
        if not source and observed and abs(observed - estimated) <= FRAME_HISTORY_SECONDS + 3:
            return True
    return False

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
    atomic_json(event.with_suffix(".companion.missed.json"), payload)
    print(f"trigger-time HD missed for {event.stem}: {reason}", flush=True)
    return False


def capture(camera, event, stage_token=None):
    """Commit only the HD frame reserved at trigger time; never recapture late."""
    claim = str(event)
    with capture_claims_lock:
        if claim in capture_claims:
            return False
        capture_claims.add(claim)
    try:
        # A second scheduler can hold a stale pending snapshot while the hot
        # committer finishes. Completed jobs are immutable and idempotent.
        if companion_complete(event):
            return True
        return _capture_reserved_frame(camera, event, stage_token)
    finally:
        with capture_claims_lock:
            capture_claims.discard(claim)


def _capture_reserved_frame(camera, event, stage_token=None):
    event_meta = event.with_suffix(".json")
    event_metadata = read_json(event_meta)
    event_id = int(event_metadata.get("event", 0) or 0)
    trigger_epoch = float(event_metadata.get("epoch", 0) or 0)
    if event_id <= 0:
        return record_missed_capture(event, event_metadata, "event identity unavailable")

    # An event ID alone is not identity: the ESP32 ring reuses slots. Find a
    # trigger-token stage explicitly bound to this exact source generation.
    deadline = time.monotonic() + TRIGGER_FRAME_DEADLINE_SECONDS
    staged_match = None
    while time.monotonic() < deadline:
        staged_match = matching_stage(event_metadata, stage_token)
        if staged_match:
            break
        time.sleep(.025)
    else:
        # A tokened hot commit may simply be waiting for archive ingestion to
        # expose the matching generation. Preserve its already-captured frame
        # and let the durable commit worker retry; never turn it into a miss.
        if stage_token:
            return False
        if generation_stage_pending(event_metadata):
            return False
        return record_missed_capture(
            event, event_metadata,
            "no generation-matched trigger-time HD frame was secured",
        )

    result, staged_metadata_path, staged_metadata = staged_match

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
        "triggerToken": staged_metadata.get("triggerToken", ""),
        "sourceGeneration": staged_metadata.get("sourceGeneration", []),
        "captureMode": ("trigger-buffer-recovered" if history_recovered
                        else "trigger-locked-continuous-frame"),
        "infraredMode": staged_metadata.get(
            "infraredMode", camera_info.get("infraredMode", "disabled")),
        "infraredTuningFile": staged_metadata.get("infraredTuningFile", ""),
        "meanLuma": staged_metadata.get("meanLuma"),
        "lowLight": bool(staged_metadata.get("lowLight", False)),
        "deadlineMs": round(TRIGGER_FRAME_DEADLINE_SECONDS * 1000),
        "deadlineMet": deadline_met,
        "eventArchiveId": int(event_metadata.get("archiveId", 0) or 0),
        "eventStorageKey": str(event_metadata.get("storageKey", event.stem)),
        "eventSignature": generation_signature(event_metadata),
    }
    destination = event.with_suffix(".companion.jpg")
    metadata_path = event.with_suffix(".companion.json")
    metadata_temp = event.with_suffix(".companion.json.tmp")
    with event_store_lock():
        # The hub may replace a recycled ring slot while this process prepares
        # metadata. Revalidate under the cross-process lock before publishing.
        current_event_metadata = read_json(event_meta)
        if (generation_signature(current_event_metadata)
                != generation_signature(event_metadata)):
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
        event_id, token = stage_commit_queue.get()
        event = EVENTS / f"event-{int(event_id):06d}.jpg"
        deadline = time.monotonic() + 30
        try:
            staged = bind_stage_generation(event_id, token, deadline)
            if not staged:
                continue
            while time.monotonic() < deadline:
                metadata = read_json(event.with_suffix(".json"))
                if (valid_event_image(event)
                        and int(metadata.get("event", 0) or 0) == int(event_id)
                        and staged.get("sourceGeneration")
                        == camera_generation_signature(metadata)):
                    committed = capture(None, event, token)
                    clear_urgent(event)
                    if committed or companion_complete(event):
                        print(f"trigger frame paired with event {event_id}", flush=True)
                        break
                time.sleep(.05)
            else:
                # Keep the immutable stage for crash/startup reconciliation;
                # reporting a delay is truthful, while fabricating a miss is not.
                print(f"trigger frame awaiting matching event generation {event_id} "
                      f"({token})", flush=True)
        finally:
            stage_commit_queue.task_done()


def recover_staged_triggers():
    """Resume durable trigger commits after a service or system restart."""
    recovered = 0
    for metadata_path in sorted(EVENTS.glob(f"{TRIGGER_STAGE_PREFIX}*.json")):
        staged = read_json(metadata_path)
        event_id = int(staged.get("event", 0) or 0)
        token = str(staged.get("triggerToken", "") or "")
        image_path = metadata_path.with_suffix(".jpg")
        if event_id <= 0 or not token or not valid_event_image(image_path):
            continue
        stage_commit_queue.put((event_id, token))
        recovered += 1
    if recovered:
        print(f"recovered {recovered} durable trigger frame(s)", flush=True)

def status_for(camera, **values):
    values.setdefault("heartbeatEpoch", int(time.time()))
    values.setdefault("workerPid", camera.pid if camera else 0)
    values.setdefault("mode", camera.mode if camera else "offline")
    values.setdefault("camera", camera.info if camera else None)
    if camera:
        values.setdefault("infrared", camera.infrared)
        values.setdefault("meanLuma", latest_frame_luma)
        values.setdefault("lowLight",
                          latest_frame_luma is not None and latest_frame_luma < 5.0)
        if latest_frame_luma is not None and latest_frame_luma < 5.0:
            values.setdefault(
                "illumination",
                "No usable light detected; an 850 nm IR illuminator is required "
                "for imaging in complete darkness",
            )
    write_status(**values)


def start_for_mode(mode):
    # One continuously warm stream serves both trigger capture and live view.
    # Reopening the camera per event is what caused stale burst captures.
    camera = start_video()
    camera.native_generation = NATIVE_VIDEO.configure(camera)
    if getattr(camera, 'native_owner', False):
        threading.Thread(target=NATIVE_VIDEO.encoded.read, args=(camera.h264_stream, camera.native_generation),
                         daemon=True, name='camera-native-h264-reader').start()
    threading.Thread(target=read_video, args=(camera,), daemon=True,
                     name="camera-continuous-reader").start()
    return camera


def reconfigure_output(camera):
    """Only the capture owner switches; recordings finish before any change."""
    global latest_live_frame, latest_live_epoch, scene_reference, scene_reference_epoch, scene_warm_until
    if not camera or camera.info.get('backend') != 'libcamera':
        return camera
    desired = camera_output.profile(camera.info)
    if desired == camera.output_profile:
        return camera
    with camera_output.switching() as allowed:
        if not allowed:
            return camera
        info = camera.info
        stop_camera(camera)
        with live_lock:
            latest_live_frame = None
            latest_live_epoch = 0
            frame_history.clear()
            scene_frames.clear()
            scene_reference = None
            scene_reference_epoch = 0
            scene_warm_until = time.monotonic() + 2.5
        replacement = None
        try:
            replacement = start_for_mode('continuous')
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                state = NATIVE_VIDEO.state()
                if state and all(state.get(key) == replacement.output_profile[key] for key in ('width', 'height')):
                    camera_output.confirm(info, replacement.output_profile)
                    return replacement
                if not worker_alive(replacement):
                    break
                time.sleep(.05)
            raise RuntimeError('New output profile did not produce matching frames')
        except Exception as error:
            if getattr(replacement, 'native_owner', False):
                native_capture_worker.mark_failed(replacement)
            else:
                camera_output.reject(info, desired)
            stop_camera(replacement)
            print('Output profile restored after failed switch: ' + str(error)[-160:], flush=True)
            # main() starts the last-good profile through its normal recovery path.
            return None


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


def main():
    global latest_live_frame, main_heartbeat
    EVENTS.mkdir(parents=True, exist_ok=True)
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
    threading.Thread(target=trigger_watcher, daemon=True, name="trigger-hot-watcher").start()
    threading.Thread(target=trigger_commit_worker, daemon=True,
                     name="trigger-frame-committer").start()
    recover_staged_triggers()
    status_for(None, available=False, ready=False, busy=False, error="discovering cameras")
    last_status = 0.0
    active_configured = camera_catalog.configured_id()
    try:
        while True:
            main_heartbeat = time.monotonic()
            camera = reconfigure_output(camera)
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
                            raise RuntimeError("continuous camera exited while warming")
                        time.sleep(.05)
                    if not warmed:
                        raise RuntimeError("continuous camera did not produce a frame")
                    if camera.info.get('backend') == 'libcamera':
                        state = NATIVE_VIDEO.state()
                        if not state or any(state.get(key) != camera.output_profile[key] for key in ('width', 'height')):
                            raise RuntimeError('Camera returned a different output size')
                        camera_output.confirm(camera.info, camera.output_profile)
                    # A local CSI/USB camera is independently useful.  The
                    # remote T-Camera trigger watcher may synchronize later;
                    # its temporary absence must never tear down a healthy
                    # local stream or prevent the Pi 4 from operating alone.
                except Exception as error:
                    if getattr(camera, 'native_owner', False):
                        native_capture_worker.mark_failed(camera)
                    elif camera and camera.info.get('backend') == 'libcamera':
                        camera_output.reject(camera.info, camera.output_profile)
                    # A process that starts but never yields a complete frame
                    # still owns the CSI/USB device.  Always reap it before a
                    # retry or every later attempt will fail behind the stale
                    # holder and the appliance can never self-heal.
                    try:
                        stop_camera(camera)
                    except Exception as cleanup_error:
                        print(f"camera warm-up cleanup failed: {str(cleanup_error)[-160:]}",
                              flush=True)
                    camera = None
                    latest_live_frame = None
                    status_for(None, available=False, ready=False, busy=False,
                               error=f"waiting for camera: {str(error)[-180:]}")
                    time.sleep(2)
                    continue

            if not worker_alive(camera):
                native_capture_worker.mark_failed(camera)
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
