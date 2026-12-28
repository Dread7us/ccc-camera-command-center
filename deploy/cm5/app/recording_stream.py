"""On-demand, bounded H.264 transport for the already-running camera preview.

This does not reopen a camera, change its settings, or move any servos.  Only
active DVR clients create encoders; the existing local MJPEG service remains
the source of truth for selected dimensions and sensor-limited frame rate.
"""
from collections import deque
import json
import logging
import math
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit


MAX_ENCODERS = 2
ENCODER_SLOTS = threading.BoundedSemaphore(MAX_ENCODERS)
STARTUP_SECONDS = 8.0
STREAM_TIMEOUT_SECONDS = 4.0
CLIENT_TIMEOUT_SECONDS = 5.0
CHUNK_BYTES = 65536
MATROSKA_SIGNATURE = b"\x1a\x45\xdf\xa3"
LOGGER = logging.getLogger(__name__)
ENCODER_PROBE_LOCK = threading.Lock()
ENCODER_PROBE_CACHE = {}
ENCODER_PROBE_SECONDS = 5.0
FAILED_PROBE_CACHE_SECONDS = 30.0


def _ffmpeg_executable():
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    candidate = Path("/usr/bin/ffmpeg")
    return str(candidate) if candidate.is_file() else None


def _supports_h264(executable):
    """Probe the encoder list once per executable revision, not per preview.

    A transient unavailable/timeout result is cached briefly so it can recover;
    a successful result stays cached until the executable changes.  This is an
    encoder inventory query, not a live capture or CPU benchmark.
    """
    try:
        revision = Path(executable).stat()
        key = (str(executable), revision.st_mtime_ns, revision.st_size)
    except OSError:
        key = (str(executable), None, None)
    with ENCODER_PROBE_LOCK:
        cached = ENCODER_PROBE_CACHE.get(key)
        now = time.monotonic()
        if cached and (cached[0] or now - cached[1] < FAILED_PROBE_CACHE_SECONDS):
            return cached[0]
        available = False
        try:
            result = subprocess.run(
                [str(executable), "-hide_banner", "-loglevel", "error", "-nostdin", "-encoders"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                timeout=ENCODER_PROBE_SECONDS)
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    fields = line.split()
                    if (len(fields) > 1 and fields[0].startswith("V")
                            and fields[1] == "libx264"):
                        available = True
                        break
        except (OSError, subprocess.SubprocessError):
            pass
        if len(ENCODER_PROBE_CACHE) >= 8:
            ENCODER_PROBE_CACHE.clear()
        ENCODER_PROBE_CACHE[key] = (available, time.monotonic())
        return available


def validated_plan(plan):
    if not isinstance(plan, dict):
        raise ValueError("The camera has no active recording plan")
    try:
        width, height = int(plan["width"]), int(plan["height"])
        rate = float(plan.get("targetFps") or plan.get("fps") or 0)
        maximum = float(plan.get("maxTargetFps") or rate)
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise ValueError("The camera recording dimensions or frame rate are invalid") from error
    if (isinstance(plan.get("width"), bool) or isinstance(plan.get("height"), bool)
            or isinstance(plan.get("targetFps"), bool) or isinstance(plan.get("fps"), bool)
            or not 16 <= width <= 8192 or not 16 <= height <= 8192
            or width % 2 or height % 2 or not math.isfinite(rate)
            or not math.isfinite(maximum) or not 1 <= rate <= 120
            or not 1 <= maximum <= 120):
        raise ValueError("The camera recording dimensions or frame rate are unsupported")
    return {"width": width, "height": height, "targetFps": min(rate, maximum)}


def recording_transport(plan):
    """Advertise this transport only for a valid active camera and encoder."""
    try:
        selected = validated_plan(plan)
    except ValueError:
        return None
    executable = _ffmpeg_executable()
    # Native packet capture is opt-in for source-local buffering. Never switch
    # existing Wi-Fi live DVR clients to a much larger stream automatically.
    native = plan.get('recordingCodec') == 'mjpeg'
    if not executable or not native and not _supports_h264(executable):
        return None
    return {"version": 1, "codec": "mjpeg" if native else "h264", "container": "matroska",
            "path": "/controls/recording.mkv", **selected}


def _local_source(source_url):
    try:
        source = urlsplit(source_url)
        valid = (source.scheme == "http"
                 and source.hostname in ("127.0.0.1", "localhost", "::1")
                 and source.path.startswith("/") and not source.username
                 and not source.password and not source.fragment)
        # Accessing .port also rejects malformed/non-numeric port values.
        source.port
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("Recording must use the existing local camera stream")
    return source_url


def encoder_command(source_url, plan, executable=None):
    selected = validated_plan(plan)
    executable = executable or _ffmpeg_executable()
    if not executable:
        raise OSError("The recording encoder is unavailable")
    source_url = _local_source(source_url)
    rate = f'{selected["targetFps"]:g}'
    if plan.get('recordingCodec') == 'mjpeg':
        # Preserve the camera's original JPEG packets: no decode, scale, FPS
        # padding, colour conversion, or CPU-heavy live H.264 encoding. Set
        # packet timestamps explicitly because newer FFmpeg MJPEG demuxers may
        # otherwise mux every copied packet at zero. One packet = one exposure.
        return [str(executable), '-hide_banner', '-loglevel', 'error', '-nostdin',
                '-rw_timeout', '2000000', '-f', 'mpjpeg',
                '-probesize', '32768', '-analyzeduration', '0', '-i', source_url,
                '-map', '0:v:0', '-an', '-c:v', 'copy', '-r', rate,
                '-bsf:v', f'setts=time_base=1/1000:pts=N*1000/{rate}:dts=N*1000/{rate}:duration=1000/{rate}',
                '-f', 'matroska', '-live', '1', '-cluster_time_limit', '250',
                '-flush_packets', '1', 'pipe:1']
    macroblocks = math.ceil(selected["width"] / 16) * math.ceil(selected["height"] / 16)
    large_frame = selected['width'] * selected['height'] > 1920 * 1080
    preset, encoder_threads = ('ultrafast', '3') if large_frame else ('veryfast', '2')
    macroblocks_per_second = macroblocks * selected["targetFps"]
    if macroblocks <= 8192 and macroblocks_per_second <= 245760:
        level = ["-level:v", "4.1"]
    elif macroblocks <= 36864 and macroblocks_per_second <= 2073600:
        level = ["-level:v", "5.2"]
    else:
        # Let libx264 choose a supported level for unusually large modes.
        level = []
    return [str(executable), "-hide_banner", "-loglevel", "error", "-nostdin",
            "-threads", "2", "-filter_threads", "2", "-rw_timeout", "2000000",
            "-f", "mjpeg", "-framerate", rate, "-use_wallclock_as_timestamps", "1",
            "-probesize", "32768", "-analyzeduration", "0", "-i", source_url,
            "-map", "0:v:0", "-an", "-vf",
            f"setpts=PTS-STARTPTS,fps=fps={rate}:round=near,format=yuv420p",
            "-fps_mode", "cfr", "-r", rate, "-c:v", "libx264", "-threads", encoder_threads,
            "-preset", preset, "-tune", "zerolatency", "-crf", "23",
            "-profile:v", "baseline", *level, "-g",
            str(max(1, round(selected["targetFps"]))), "-sc_threshold", "0",
            "-f", "matroska", "-live", "1", "-cluster_time_limit", "250",
            "-flush_packets", "1", "pipe:1"]


def _queue_output(process, chunks, stop):
    try:
        while not stop.is_set():
            body = process.stdout.read1(CHUNK_BYTES)
            if not body:
                break
            while not stop.is_set():
                try:
                    chunks.put(body, timeout=.1)
                    break
                except queue.Full:
                    continue
    except (OSError, ValueError):
        pass
    finally:
        while not stop.is_set():
            try:
                chunks.put(None, timeout=.1)
                break
            except queue.Full:
                continue


def _drain_diagnostics(process, tail, stop):
    try:
        while not stop.is_set():
            line = process.stderr.readline()
            if not line:
                break
            tail.append(line.decode("utf-8", "replace").strip()[-400:])
    except (OSError, ValueError):
        pass


def _cleanup_encoder(process, stop, workers):
    stop.set()
    if process is not None:
        try:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=3)
        except (OSError, subprocess.SubprocessError):
            try:
                process.kill()
                process.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
    for worker in workers:
        worker.join(timeout=.5)


def _unavailable(handler, message):
    body = json.dumps({"error": message}, separators=(",", ":")).encode()
    try:
        handler.send_response(503)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Connection", "close")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        handler.wfile.flush()
    except (OSError, ValueError):
        pass
    handler.close_connection = True
    return False


def serve_recording(handler, source_url, plan):
    """Stream one source encoder; return whether valid video headers were sent.

    Failures before the first Matroska output return 503.  A disconnect/error
    after streaming starts closes the response without inserting JSON into
    video bytes.  Bounded queues and client timeouts prevent slow consumers
    from growing memory or blocking the existing preview/camera worker.
    """
    try:
        command = encoder_command(source_url, plan)
    except (OSError, ValueError) as error:
        return _unavailable(handler, str(error))
    if not ENCODER_SLOTS.acquire(blocking=False):
        return _unavailable(handler, "Recording capacity is busy; retry shortly")
    process = None
    stop = threading.Event()
    workers = []
    tail = deque(maxlen=24)
    headers_sent = False
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        chunks = queue.Queue(maxsize=2)
        workers = [threading.Thread(target=_queue_output,
                                    args=(process, chunks, stop), daemon=True,
                                    name="dvr-source-output"),
                   threading.Thread(target=_drain_diagnostics,
                                    args=(process, tail, stop), daemon=True,
                                    name="dvr-source-diagnostics")]
        for worker in workers:
            worker.start()
        deadline = time.monotonic() + STARTUP_SECONDS
        first = bytearray()
        while len(first) < len(MATROSKA_SIGNATURE):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OSError("The camera recording encoder timed out before its first frame")
            try:
                body = chunks.get(timeout=remaining)
            except queue.Empty as error:
                raise OSError("The camera recording encoder produced no video") from error
            if body is None:
                raise OSError("The camera recording encoder stopped before its first frame")
            first.extend(body)
        if not first.startswith(MATROSKA_SIGNATURE):
            raise OSError("The camera recording encoder returned invalid video")
        connection = getattr(handler, "connection", None)
        if connection is not None:
            connection.settimeout(CLIENT_TIMEOUT_SECONDS)
        handler.send_response(200)
        handler.send_header("Content-Type", "video/x-matroska")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Connection", "close")
        handler.end_headers()
        headers_sent = True
        handler.wfile.write(bytes(first))
        handler.wfile.flush()
        while not stop.is_set():
            try:
                body = chunks.get(timeout=STREAM_TIMEOUT_SECONDS)
            except queue.Empty as error:
                raise OSError("The camera recording transport stalled") from error
            if body is None:
                break
            handler.wfile.write(body)
            handler.wfile.flush()
        return True
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if not headers_sent:
            LOGGER.warning("Source recording unavailable: %s; %s", error, " | ".join(tail)[-700:])
            return _unavailable(handler, "Camera recording unavailable; retry shortly")
        return True
    finally:
        handler.close_connection = True
        _cleanup_encoder(process, stop, workers)
        ENCODER_SLOTS.release()
