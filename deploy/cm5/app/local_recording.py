"""Bounded source-local original-frame recordings; network transfer is separate.

Only the archive service's existing private namespace can submit jobs. A job is
idempotent, finite, pinned to one physical camera and capture-time orientation.
No incomplete file is exported or deleted. Release needs a verified receipt for
both the original video and its metadata from the central archive.
"""
from collections import deque
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import urllib.request

from recording_stream import encoder_command, validated_plan

JOB_ID = re.compile(r'[a-f0-9]{32}')
CAMERA_ID = re.compile(r'[a-zA-Z0-9_-]{1,100}')
ARCHIVE_ID = re.compile(r'[a-z0-9_-]{1,40}')
MAX_SECONDS = 60
MAX_BYTES = 6 * 1024**3
RESERVE = 2 * 1024**3


def atomic_json(path, data):
    temp = path.with_suffix('.tmp')
    with temp.open('w', encoding='utf-8') as out:
        json.dump(data, out, separators=(',', ':'))
        out.flush()
        os.fsync(out.fileno())
    os.replace(temp, path)
    if os.name != 'nt':
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def checksum(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def camera_state(*, starting=True):
    def get(url):
        with urllib.request.urlopen(url, timeout=2) as response:
            return json.loads(response.read(256 * 1024))
    cameras = get('http://127.0.0.1/cameras')
    selected = cameras.get('selected') or {}
    worker = (cameras.get('worker') or {}).get('camera') or {}
    if not selected.get('connected') or worker.get('id') != selected.get('id'):
        raise OSError('Selected camera is not the active capture worker')
    plan = get('http://127.0.0.1:8091/stream-state')
    selected_plan = validated_plan(plan)
    if starting and float(plan.get('fps') or 0) < selected_plan['targetFps'] * .95:
        raise OSError('Camera source frame rate is not ready for full-rate recording')
    return selected['id'], selected_plan


def receipt(path):
    info = path.stat()
    return dict(name=path.name, bytes=info.st_size, mtime=info.st_mtime_ns,
                id=hashlib.sha256(('videos/' + path.name + '/' + str(info.st_mtime_ns)).encode()).hexdigest(),
                sha=checksum(path))


class LocalRecorder:
    def __init__(self, videos, state_dir):
        self.root = Path(videos)
        self.jobs = Path(state_dir) / 'buffered-jobs'
        for folder in (self.root, self.jobs):
            if folder.is_symlink():
                raise OSError('Unsafe recording directory')
            folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.active = {}
        # Service restarts must not publish half-written files as successes.
        for path in self.jobs.glob('*.json'):
            if path.is_symlink() or not JOB_ID.fullmatch(path.stem):
                continue
            data = json.loads(path.read_text())
            if data.get('state') in ('starting', 'recording', 'finalizing'):
                data.update(state='error', error='Recording interrupted by a service restart; partial retained')
                atomic_json(path, data)

    def path(self, job):
        if not isinstance(job, str) or not JOB_ID.fullmatch(job):
            raise ValueError('Invalid recording job')
        path = self.jobs / (job + '.json')
        if path.is_symlink():
            raise ValueError('Unsafe recording job')
        return path

    def status(self, job):
        with self.lock:
            return json.loads(self.path(job).read_text())

    def capabilities(self):
        """Describe actual source support through the existing private export."""
        try:
            with urllib.request.urlopen('http://127.0.0.1:8091/preroll-state', timeout=2) as response:
                value = json.loads(response.read(65537))
            if not isinstance(value, dict) or value.get('version') != 1:
                raise ValueError('Unknown pre-roll capture capability')
            return dict(preRoll=value)
        except (OSError, ValueError, TypeError):
            return dict(preRoll=dict(available=False, maxSeconds=0,
                                     reason='The selected camera has no ready pre-roll buffer'))

    def update(self, job, **fields):
        with self.lock:
            data = self.status(job)
            data.update(fields)
            atomic_json(self.path(job), data)
            return data

    def start(self, data):
        job = data.get('id')
        path = self.path(job)
        camera, archive = data.get('cameraId'), data.get('archiveCameraId')
        orientation = data.get('orientation')
        seconds = data.get('seconds')
        kind = data.get('kind')
        pre_roll = data.get('preRollSeconds', 0)
        if (not isinstance(camera, str) or not CAMERA_ID.fullmatch(camera)
                or not isinstance(archive, str) or not ARCHIVE_ID.fullmatch(archive)
                or kind not in ('motion', 'manual', 'dvr')
                or not isinstance(orientation, dict) or orientation.get('cameraId') != camera
                or isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or not 1 <= seconds <= MAX_SECONDS
                or isinstance(pre_roll, bool) or not isinstance(pre_roll, (int, float))
                or not math.isfinite(pre_roll) or not 0 <= pre_roll <= 5):
            raise ValueError('Invalid bounded recording request')
        # Store/compare the complete request: a retried POST cannot create a
        # second recording or substitute another camera/orientation for a job.
        request = dict(id=job, cameraId=camera, archiveCameraId=archive,
                       seconds=seconds, kind=kind, orientation=orientation)
        # Omitted means the original protocol byte-for-byte, including durable
        # retry comparisons for jobs created before pre-roll was installed.
        if 'preRollSeconds' in data:
            request['preRollSeconds'] = pre_roll
        with self.lock:
            if path.exists():
                old = self.status(job)
                if old.get('request') != request:
                    raise ValueError('Recording job identity changed')
                return old
            if len(self.active) >= 2:
                raise OSError('Local recording capacity is busy')
            selected, plan = camera_state()
            if selected != camera:
                raise ValueError('Requested camera is no longer selected')
            estimate = plan['width'] * plan['height'] * plan['targetFps'] * (seconds + pre_roll) * .22
            if shutil.disk_usage(self.root).free < RESERVE + estimate:
                raise OSError('Local recording paused to preserve the storage reserve; unarchived clips retained')
            name = f"{kind}-{archive}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{job}.mkv"
            state = dict(id=job, request=request, state='starting', name=name, plan=plan,
                         createdEpoch=time.time(), error='', frames=0)
            atomic_json(path, state)
            stop = threading.Event()
            self.active[job] = stop
            threading.Thread(target=self.capture, args=(job, stop), daemon=True,
                             name='local-dvr-' + job[:8]).start()
            return state

    def stop(self, job):
        with self.lock:
            self.path(job)
            if job in self.active:
                self.active[job].set()
            return self.status(job)

    def capture(self, job, stop):
        if self.status(job)['request'].get('preRollSeconds', 0) > 0:
            from preroll_recording import capture
            # Keep validating the physical camera and plan while recording.
            # The finite stream validates actual exposure timing at completion.
            return capture(self, job, stop, lambda: camera_state(starting=False), encoder_command)
        process = None
        tail = deque(maxlen=12)
        progress = {'frames': 0, 'first': 0.0, 'last': 0.0}
        try:
            state = self.status(job)
            request, plan = state['request'], state['plan']
            final = self.root / state['name']
            partial = final.with_suffix('.mkv.partial')
            if final.exists() or partial.exists() or final.is_symlink() or partial.is_symlink():
                raise OSError('Recording destination already exists')
            fps = plan['targetFps']
            count = round(request['seconds'] * fps)
            command = encoder_command('http://127.0.0.1:8091/stream.mjpg', dict(plan, recordingCodec='mjpeg'))
            command.remove('-nostdin')
            end = command.index('-live')
            command = command[:end] + ['-frames:v', str(count), '-fs', str(MAX_BYTES),
                                      '-stats_period', '0.25', '-progress', 'pipe:1', '-n', str(partial)]
            # The suffix is intentionally .partial; format remains explicitly Matroska.
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, bufsize=1)
            def read_progress():
                for line in process.stdout:
                    if line.startswith('frame='):
                        frames = int(line.split('=', 1)[1])
                        if frames > progress['frames']:
                            now = time.monotonic()
                            if not progress['first']:
                                progress['first'] = now
                            progress.update(frames=frames, last=now)
            def read_errors():
                for line in process.stderr:
                    tail.append(line.strip()[-300:])
            readers = [threading.Thread(target=read_progress, daemon=True), threading.Thread(target=read_errors, daemon=True)]
            for thread in readers:
                thread.start()
            started = time.monotonic()
            last_camera_check = 0
            sent_stop = False
            while process.poll() is None:
                now = time.monotonic()
                if now - last_camera_check >= 1:
                    selected, current = camera_state()
                    if selected != request['cameraId'] or current != plan:
                        raise OSError('Camera or recording profile changed during capture; partial retained')
                    last_camera_check = now
                if shutil.disk_usage(self.root).free < RESERVE + 64 * 1024**2:
                    raise OSError('Recording stopped before storage reserve; partial retained')
                if progress['first']:
                    self.update(job, state='recording', frames=progress['frames'],
                                startedEpoch=time.time() - (now - progress['first']))
                elif now - started > 8:
                    raise OSError('Camera produced no recording frames')
                if now - started > request['seconds'] * 1.15 + 8:
                    raise OSError('Camera recording fell behind its requested duration; partial retained')
                if stop.is_set() and not sent_stop:
                    process.stdin.write('q\n')
                    process.stdin.flush()
                    sent_stop = True
                time.sleep(.25)
            for thread in readers:
                thread.join(timeout=2)
            self.update(job, state='finalizing', frames=progress['frames'])
            if process.returncode != 0:
                raise OSError('Local recording failed: ' + ' | '.join(tail)[-350:])
            probe = subprocess.run([shutil.which('ffprobe') or '/usr/bin/ffprobe', '-v', 'error', '-select_streams', 'v:0',
                                    '-count_packets', '-show_entries', 'stream=width,height,nb_read_packets:format=duration',
                                    '-of', 'json', str(partial)], capture_output=True, text=True, timeout=60, check=True)
            info = json.loads(probe.stdout)
            stream = info['streams'][0]
            frames = int(stream['nb_read_packets'])
            duration = float(info['format']['duration'])
            elapsed = progress['last'] - progress['first']
            if (frames < 2 or (not sent_stop and frames != count)
                    or (stream['width'], stream['height']) != (plan['width'], plan['height'])
                    or abs(duration - frames / fps) > .1
                    or elapsed > frames / fps * 1.05 + .5
                    or partial.stat().st_size >= MAX_BYTES):
                raise OSError('Recording failed full-resolution/frame-timing validation; partial retained')
            with partial.open('r+b') as stream_file:
                os.fsync(stream_file.fileno())
            metadata = final.with_suffix('.json')
            atomic_json(metadata, dict(source='dvr-video', cameraId=request['archiveCameraId'],
                        hardwareCameraId=request['cameraId'], orientation=request['orientation'],
                        originalUnmodified=True, recording=dict(codec='mjpeg', buffered=True,
                        width=plan['width'], height=plan['height'], fps=fps, frames=frames, duration=duration)))
            os.replace(partial, final)
            receipts = [receipt(final), receipt(metadata)]
            self.update(job, state='complete', frames=frames, duration=duration,
                        completedEpoch=time.time(), files=receipts)
        except Exception as error:
            self.update(job, state='error', error=str(error)[:500])
        finally:
            # A stopped encoder can close stdin before our buffered pipe does.
            # Releasing its reservation must survive all cleanup failures.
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
                with self.lock:
                    self.active.pop(job, None)

    def acknowledge(self, job, files):
        with self.lock:
            data = self.status(job)
            if data['state'] == 'archived':
                return data
            if data['state'] != 'complete' or files != data.get('files'):
                raise ValueError('Verified video and metadata receipts are required')
            paths = []
            for item in files:
                path = self.root / item['name']
                if path.is_symlink() or path.parent != self.root or not path.is_file():
                    raise OSError('Unsafe source release')
                info = path.stat()
                if info.st_size != item['bytes'] or info.st_mtime_ns != item['mtime']:
                    raise OSError('Source changed; it will not be released')
                paths.append(path)
            # Persist acknowledgement first. A crash can leave extra originals,
            # but cannot turn an unverified clip into a deletion candidate.
            self.update(job, state='archived', archivedEpoch=time.time())
            for path in paths:
                path.unlink()
            return self.status(job)
