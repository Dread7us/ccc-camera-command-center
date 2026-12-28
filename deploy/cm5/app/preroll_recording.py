"""Finite, source-local original-packet recorder for the pre-roll stream.

The existing LocalRecorder remains responsible for job identity, capacity,
verified archive receipts and release. This adapter only changes its input to
the capture service's atomic history-plus-live stream.
"""
from collections import deque
import json
import math
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from motion_preroll import BOUNDARY, MAX_FRAME_BYTES, MAX_SECONDS


def _finite(value, minimum, maximum):
    value = float(value)
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError('Invalid pre-roll stream metadata')
    return value


def stream_metadata(response, request, plan):
    if response.headers.get_content_type() != 'multipart/x-mixed-replace':
        raise OSError('The camera did not return the original pre-roll stream')
    if response.headers.get_param('boundary') != BOUNDARY.decode():
        raise OSError('Unexpected original pre-roll stream boundary')
    headers = response.headers
    value = lambda name: headers['X-CCC-' + name]
    if (value('Camera-Id') != request['cameraId']
            or _finite(value('Width'), 16, 8192) != plan['width']
            or _finite(value('Height'), 16, 8192) != plan['height']
            or _finite(value('FPS'), 1, 120) != plan['targetFps']
            or _finite(value('Pre-Roll-Requested'), 0, MAX_SECONDS) != request['preRollSeconds']):
        raise OSError('Original pre-roll camera identity or plan changed')
    pre_frames = _finite(value('Pre-Roll-Frames'), 0, math.ceil(MAX_SECONDS * 120))
    post_frames = _finite(value('Post-Frames'), 1, 60 * 120)
    if (int(pre_frames) != pre_frames or int(post_frames) != post_frames
            or pre_frames > round(request['preRollSeconds'] * plan['targetFps'])
            or post_frames != round(request['seconds'] * plan['targetFps'])):
        raise OSError('Original pre-roll frame count did not match the request')
    boundary = _finite(value('Boundary-Sequence'), 1, 2**53)
    generation = _finite(value('Generation'), 1, 2**53)
    if int(boundary) != boundary or int(generation) != generation:
        raise OSError('Invalid original exposure boundary')
    seconds = _finite(value('Pre-Roll-Seconds'), 0, MAX_SECONDS + 1 / plan['targetFps'])
    first_epoch = _finite(value('First-Epoch'), 1, 2**53)
    return dict(preFrames=int(pre_frames), postFrames=int(post_frames), seconds=seconds,
                firstEpoch=first_epoch, boundary=int(boundary), generation=int(generation))


def _line(response, maximum=256):
    line = response.readline(maximum + 1)
    if not line or len(line) > maximum or not line.endswith(b'\r\n'):
        raise OSError('Original recording frame header ended unexpectedly')
    return line


def _exact(response, size):
    body = bytearray()
    while len(body) < size:
        chunk = response.read(min(65536, size - len(body)))
        if not chunk:
            raise OSError('Original recording frame was truncated')
        body.extend(chunk)
    return bytes(body)


def frames(response, count, first_sequence):
    """Strict finite multipart parser, bounded to one original JPEG at a time."""
    for index in range(count):
        if _line(response) != b'--' + BOUNDARY + b'\r\n':
            raise OSError('Original recording stream ended before every expected exposure')
        headers = {}
        for _ in range(8):
            line = _line(response)
            if line == b'\r\n':
                break
            try:
                key, value = line[:-2].decode('ascii').split(':', 1)
            except (UnicodeError, ValueError) as error:
                raise OSError('Invalid original frame header') from error
            key = key.lower()
            if key in headers:
                raise OSError('Duplicate original frame header')
            headers[key] = value.strip()
        else:
            raise OSError('Too many original frame headers')
        try:
            size = int(headers['content-length'])
            sequence = int(headers['x-ccc-sequence'])
            epoch = _finite(headers['x-ccc-captured-epoch'], 1, 2**53)
        except (KeyError, ValueError, OverflowError) as error:
            raise OSError('Invalid original exposure metadata') from error
        if (headers.get('content-type') != 'image/jpeg'
                or not 1024 <= size <= MAX_FRAME_BYTES
                or sequence != first_sequence + index):
            raise OSError('Original exposure was skipped, duplicated or oversized')
        body = _exact(response, size)
        if (not body.startswith(b'\xff\xd8') or not body.endswith(b'\xff\xd9')
                or _exact(response, 2) != b'\r\n'):
            raise OSError('Original camera JPEG was not complete')
        yield body, epoch


def check_capture_rate(first, last, frames, fps):
    """Measure the live exposures separately so the history cannot mask a slowdown."""
    if frames < 2:
        return
    elapsed = last - first
    if not math.isfinite(elapsed) or elapsed <= 0 or elapsed > (frames - 1) / (fps * .95):
        raise OSError(f'Camera timing fell outside the recording range ({frames} frames in {elapsed:.2f}s). Partial retained.')


def capture(recorder, job, stop, camera_state, encoder_command, opener=None):
    # Import only when this opt-in adapter is used. The legacy recorder and
    # tests retain exactly the existing no-pre-roll input and stop behavior.
    from local_recording import MAX_BYTES, RESERVE, atomic_json, receipt
    process = response = None
    readers = []
    feed_stop = threading.Event()
    tail = deque(maxlen=12)
    feed = dict(frames=0, firstEpoch=0., postEpoch=0., lastEpoch=0., error='')
    progress = dict(frames=0, first=0., last=0.)
    try:
        opener = opener or urllib.request.urlopen
        state = recorder.status(job)
        request, plan = state['request'], state['plan']
        final = recorder.root / state['name']
        partial = final.with_suffix('.mkv.partial')
        if final.exists() or partial.exists() or final.is_symlink() or partial.is_symlink():
            raise OSError('Recording destination already exists')
        fps = plan['targetFps']
        query = urllib.parse.urlencode(dict(cameraId=request['cameraId'], width=plan['width'],
            height=plan['height'], fps=fps, seconds=request['seconds'], preRollSeconds=request['preRollSeconds']))
        response = opener('http://127.0.0.1:8091/preroll.mjpg?' + query, timeout=6)
        metadata = stream_metadata(response, request, plan)
        count = metadata['preFrames'] + metadata['postFrames']
        recorder.update(job, preRollRequestedSeconds=request['preRollSeconds'],
                        preRollSeconds=metadata['seconds'], preRollFrames=metadata['preFrames'],
                        preRollStartedEpoch=metadata['firstEpoch'],
                        preRollTruncated=metadata['preFrames'] < max(0, round(request['preRollSeconds'] * fps) - 1))
        command = encoder_command('http://127.0.0.1:8091/stream.mjpg', dict(plan, recordingCodec='mjpeg'))
        command.remove('-nostdin')
        # The strict parser removes transport boundaries, but never changes a
        # JPEG packet. The demuxer therefore receives concatenated originals.
        command[command.index('-f') + 1] = 'mjpeg'
        source_index = command.index('-i')
        command[source_index + 1] = 'pipe:0'
        command[source_index:source_index] = ['-framerate', f'{fps:g}']
        if '-rw_timeout' in command:
            at = command.index('-rw_timeout')
            del command[at:at + 2]
        end = command.index('-live')
        command = command[:end] + ['-frames:v', str(count), '-fs', str(MAX_BYTES),
                                  '-stats_period', '0.25', '-progress', 'pipe:1', '-n', str(partial)]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, bufsize=0)

        def read_progress():
            try:
                for line in process.stdout:
                    if line.startswith(b'frame='):
                        value = int(line.split(b'=', 1)[1])
                        if value > progress['frames']:
                            now = time.monotonic()
                            if not progress['first']:
                                progress['first'] = now
                            progress.update(frames=value, last=now)
            except (OSError, ValueError):
                pass

        def read_errors():
            try:
                for line in process.stderr:
                    tail.append(line.decode('utf-8', 'replace').strip()[-300:])
            except OSError:
                pass

        def feed_originals():
            try:
                first = metadata['boundary'] - metadata['preFrames'] + 1
                for index, (jpeg, epoch) in enumerate(frames(response, count, first)):
                    if feed_stop.is_set():
                        break
                    if stop.is_set() and index >= metadata['preFrames']:
                        # A stop may arrive and finish between progress polls.
                        feed['stopped'] = True
                        break
                    if feed['lastEpoch'] and epoch < feed['lastEpoch']:
                        raise OSError('Original capture timestamps moved backwards')
                    view = memoryview(jpeg)
                    while view:
                        written = process.stdin.write(view)
                        if not written:
                            raise OSError('Original recording encoder stopped accepting frames')
                        view = view[written:]
                    if not feed['firstEpoch']:
                        feed['firstEpoch'] = epoch
                    if index >= metadata['preFrames'] and not feed['postEpoch']:
                        feed['postEpoch'] = epoch
                    feed.update(frames=index + 1, lastEpoch=epoch)
            except Exception as error:
                if not feed_stop.is_set():
                    feed['error'] = str(error)[:300]
            finally:
                try:
                    process.stdin.close()
                except (OSError, ValueError):
                    pass
                response.close()

        readers = [threading.Thread(target=read_progress, daemon=True),
                   threading.Thread(target=read_errors, daemon=True),
                   threading.Thread(target=feed_originals, daemon=True)]
        for reader in readers:
            reader.start()
        began, last_camera_check = time.monotonic(), 0
        while process.poll() is None:
            now = time.monotonic()
            if now - last_camera_check >= 1:
                selected, current = camera_state()
                if selected != request['cameraId'] or current != plan:
                    raise OSError('Camera or recording profile changed during capture; partial retained')
                last_camera_check = now
            if shutil.disk_usage(recorder.root).free < RESERVE + 64 * 1024**2:
                raise OSError('Recording stopped before storage reserve; partial retained')
            if feed['error']:
                raise OSError(feed['error'])
            if feed['postEpoch']:
                recorder.update(job, state='recording', frames=progress['frames'], startedEpoch=feed['postEpoch'])
            elif now - began > 8:
                raise OSError('Camera produced no post-trigger recording frames')
            if now - began > request['seconds'] * 1.15 + 8:
                raise OSError('Camera recording fell behind its requested duration; partial retained')
            time.sleep(.25)
        for reader in readers:
            reader.join(timeout=2)
        if any(reader.is_alive() for reader in readers):
            raise OSError('Original recording readers did not finish')
        if feed['error']:
            raise OSError(feed['error'])
        recorder.update(job, state='finalizing', frames=progress['frames'])
        if process.returncode != 0:
            raise OSError('Local pre-roll recording failed: ' + ' | '.join(tail)[-350:])
        probe = subprocess.run([shutil.which('ffprobe') or '/usr/bin/ffprobe', '-v', 'error',
            '-select_streams', 'v:0', '-count_packets', '-show_entries',
            'stream=width,height,nb_read_packets:format=duration', '-of', 'json', str(partial)],
            capture_output=True, text=True, timeout=60, check=True)
        info = json.loads(probe.stdout)
        stream = info['streams'][0]
        actual = int(stream['nb_read_packets'])
        duration = float(info['format']['duration'])
        elapsed = progress['last'] - progress['first']
        if actual != count and not feed.get('stopped'):
            raise OSError(f'Camera delivered {actual} of {count} expected frames. Partial retained.')
        if (actual < 2 or actual != feed['frames'] or actual <= metadata['preFrames']
                or (stream['width'], stream['height']) != (plan['width'], plan['height'])
                or abs(duration - actual / fps) > .1
                or elapsed > actual / fps * 1.05 + .5 or partial.stat().st_size >= MAX_BYTES):
            raise OSError('Recording failed original pre-roll/frame-timing validation; partial retained')
        check_capture_rate(feed['postEpoch'], feed['lastEpoch'], actual - metadata['preFrames'], fps)
        with partial.open('r+b') as stream_file:
            os.fsync(stream_file.fileno())
        pre_frames = min(actual, metadata['preFrames'])
        recording = dict(codec='mjpeg', buffered=True, width=plan['width'], height=plan['height'],
            fps=fps, frames=actual, duration=duration, preRollRequestedSeconds=request['preRollSeconds'],
            preRollFrames=pre_frames, preRollSeconds=metadata['seconds'],
            preRollTruncated=pre_frames < max(0, round(request['preRollSeconds'] * fps) - 1),
            postTriggerFrames=actual - pre_frames, captureStartedEpoch=feed['firstEpoch'],
            postTriggerStartedEpoch=feed['postEpoch'], captureEndedEpoch=feed['lastEpoch'])
        sidecar = final.with_suffix('.json')
        atomic_json(sidecar, dict(source='dvr-video', cameraId=request['archiveCameraId'],
            hardwareCameraId=request['cameraId'], orientation=request['orientation'],
            originalUnmodified=True, recording=recording))
        os.replace(partial, final)
        recorder.update(job, state='complete', frames=actual, duration=duration,
                        completedEpoch=time.time(), files=[receipt(final), receipt(sidecar)])
    except Exception as error:
        recorder.update(job, state='error', error=str(error)[:500])
    finally:
        feed_stop.set()
        if response is not None:
            response.close()
        try:
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream:
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass
        finally:
            for reader in readers:
                reader.join(timeout=2)
            with recorder.lock:
                recorder.active.pop(job, None)
