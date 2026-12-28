"""Exact sparse JPEG batching for immutable short derived fast previews only.

All validation finishes before inference. Unsupported inputs retain the entire
legacy seek path; cancellation never falls back. No source/job/settings writes.
"""
import bisect
import io
import json
import math
import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from PIL import Image

CACHE = Path('/var/lib/camera-storage/video-playback')
MAX_INPUT_BYTES = 120*1024**2
MAX_METADATA_BYTES = 8*1024**2
MAX_JPEG_BYTES = 4*1024**2
MAX_BATCH_BYTES = 48*1024**2


class Unsupported(Exception):
    pass


class Interrupted(Exception):
    pass


def eligible_proxy(path, cache=CACHE):
    try:
        path=Path(path);cache=Path(cache)
        return (path.parent==cache and cache.resolve()==cache and not cache.is_symlink()
                and re.fullmatch(r'[a-f0-9]{64}\.[a-f0-9]{20}\.fast\.mp4',path.name) is not None
                and not path.is_symlink() and path.is_file()
                and 0<path.stat().st_size<=MAX_INPUT_BYTES)
    except OSError:
        return False


def _check_pause(should_pause):
    if should_pause and should_pause():
        raise Interrupted('Analysis yielded to foreground work')


def bounded_output(command, *, max_bytes, timeout, should_pause=None, heartbeat=None):
    """Read pipes through a bounded queue; every exit kills/reaps the child."""
    _check_pause(should_pause)
    child=None;reader=None;stopping=threading.Event();messages=queue.Queue(maxsize=4)
    result=bytearray();deadline=time.monotonic()+timeout;last_pulse=0
    def send(value):
        while not stopping.is_set():
            try:messages.put(value,timeout=.1);return
            except queue.Full:continue
    def read_pipe():
        try:
            while not stopping.is_set():
                chunk=child.stdout.read(65536)
                if not chunk:break
                send(chunk)
        except (OSError,ValueError) as error:send(error)
        finally:send(None)
    try:
        child=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL,bufsize=0)
        reader=threading.Thread(target=read_pipe,name='coral-batch-reader',daemon=True);reader.start()
        while True:
            _check_pause(should_pause)
            now=time.monotonic()
            if now>=deadline:raise Unsupported('Decoder exceeded bounded lifetime')
            if heartbeat and now-last_pulse>=.25:heartbeat();last_pulse=now
            try:chunk=messages.get(timeout=min(.1,max(.001,deadline-now)))
            except queue.Empty:continue
            if chunk is None:break
            if isinstance(chunk,Exception):raise Unsupported('Decoder pipe failed') from chunk
            if len(result)+len(chunk)>max_bytes:raise Unsupported('Decoder exceeded output bound')
            result.extend(chunk)
        _check_pause(should_pause)
        remaining=max(.001,deadline-time.monotonic())
        if child.wait(timeout=min(2,remaining))!=0:raise Unsupported('Decoder failed')
        return bytes(result)
    except (OSError,subprocess.SubprocessError) as error:
        raise Unsupported('Decoder unavailable or timed out') from error
    finally:
        stopping.set()
        if child is not None:
            if child.poll() is None:child.kill()
            try:child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill();child.wait(timeout=2)
            if reader is not None:reader.join(timeout=2)
            if child.stdout is not None:child.stdout.close()


def probe_duration(path, *, should_pause=None, heartbeat=None):
    command=['nice','-n','10','ffprobe','-v','error','-show_entries','format=duration',
             '-of','default=noprint_wrappers=1:nokey=1',str(path)]
    try:
        data=bounded_output(command,max_bytes=4096,timeout=12,
                            should_pause=should_pause,heartbeat=heartbeat)
        duration=float(data.decode().strip())
        return duration if math.isfinite(duration) and duration>0 else 0.0
    except (Unsupported,ValueError,UnicodeError,OverflowError):
        return 0.0


def _revision(path):
    info=Path(path).stat()
    return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns


def plan_from_metadata(metadata, offsets):
    """Return selected decode indices only when strict eligibility is proved."""
    streams = metadata.get('streams') or []
    if len(streams) != 1 or streams[0].get('codec_name') != 'h264':
        raise Unsupported('Only one H264 derived stream is supported')
    stream = streams[0]
    try:
        duration = float(metadata['format']['duration'])
        start = float(metadata['format']['start_time'])
        stream_start = float(stream['start_time'])
        frame_stamps = [float(f['best_effort_timestamp_time']) for f in metadata.get('frames', [])]
        packet_stamps = sorted(float(p['pts_time']) for p in metadata.get('packets', []))
        # With both -show_frames and -show_packets FFprobe uses a combined array.
        combined = metadata.get('packets_and_frames') or []
        if combined:
            frame_stamps = [float(f['best_effort_timestamp_time']) for f in combined if f['type'] == 'frame']
            packet_stamps = sorted(float(f['pts_time']) for f in combined if f['type'] == 'packet')
        offsets = [float(f'{offset:.3f}') for offset in offsets]
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise Unsupported('Incomplete timestamp metadata') from error
    if (not math.isfinite(duration) or not 0 < duration <= 60 or start != 0 or stream_start != 0
            or not frame_stamps or not packet_stamps or frame_stamps[0] != 0
            or packet_stamps[0] != 0 or not offsets or len(offsets) > 64):
        raise Unsupported('Requires short, finite, zero-start timestamps')
    if any(not math.isfinite(t) or not 0 <= t < duration for t in frame_stamps + packet_stamps + offsets):
        raise Unsupported('Non-finite or out-of-range timestamps')
    if any(a >= b for a, b in zip(frame_stamps, frame_stamps[1:])):
        raise Unsupported('Presented frames must increase strictly')
    gaps = [b-a for a, b in zip(offsets, offsets[1:])]
    if any(g <= 0 for g in gaps):
        raise Unsupported('Sample offsets must increase strictly')
    min_gap = min(gaps, default=duration + 1)
    for stamps in (packet_stamps, frame_stamps):
        if any(not 0 < b-a < min_gap for a, b in zip(stamps, stamps[1:])):
            raise Unsupported('A frame/packet gap could reuse samples')
    indices = [bisect.bisect_left(frame_stamps, offset - 1e-9) for offset in offsets]
    if any(i >= len(frame_stamps) for i in indices):
        # Deliberately leave proven final-PTS tail retry to existing legacy code.
        raise Unsupported('Tail sample requires existing last-PTS fallback')
    if len(indices) != len(set(indices)):
        raise Unsupported('Samples would reuse a frame')
    return {'indices': indices, 'offsets': offsets, 'selectedPts': [frame_stamps[i] for i in indices],
            'duration': duration, 'frameCount': len(frame_stamps), 'packetCount': len(packet_stamps)}

def jpeg_command(path, *, offset=None, plan=None, benchmark=False):
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
               '-threads', '1', '-filter_threads', '1']
    if benchmark:
        command[command.index('error')] = 'info'
        command += ['-benchmark']
    if offset is not None:
        command += ['-ss', f'{offset:.3f}']
    command += ['-protocol_whitelist', 'file,pipe', '-i', str(path)]
    if plan is None:
        command += ['-frames:v', '1']
        filters = 'scale=960:960:force_original_aspect_ratio=decrease'
    else:
        select = '+'.join(f'eq(n\\,{index})' for index in plan['indices'])
        filters = f'select={select},scale=960:960:force_original_aspect_ratio=decrease'
        command += ['-fps_mode', 'passthrough', '-frames:v', str(len(plan['indices']))]
    command += ['-threads', '1', '-vf', filters, '-q:v', '4',
                '-f', 'image2pipe', '-vcodec', 'mjpeg', 'pipe:1']
    return command


def split_verified_jpegs(data, expected, *, should_pause=None, heartbeat=None):
    images=[];position=0;size=None
    while position<len(data):
        _check_pause(should_pause)
        if heartbeat:heartbeat()
        if data[position:position+2]!=b'\xff\xd8':raise Unsupported('Unexpected JPEG boundary')
        end=data.find(b'\xff\xd9',position+2)
        if end<0:raise Unsupported('Incomplete JPEG')
        image=data[position:end+2];position=end+2
        if not 1024<=len(image)<=MAX_JPEG_BYTES:raise Unsupported('JPEG size outside bounds')
        try:
            with Image.open(io.BytesIO(image)) as decoded:
                if decoded.format!='JPEG' or not all(0<n<=960 for n in decoded.size):
                    raise Unsupported('Unexpected decoded JPEG dimensions')
                if size is not None and decoded.size!=size:raise Unsupported('Dimensions changed mid-clip')
                size=decoded.size;decoded.load()
        except (OSError,ValueError,Image.DecompressionBombError) as error:
            raise Unsupported('Invalid decoded JPEG') from error
        images.append(image)
        if len(images)>expected:raise Unsupported('Extra decoded sample')
    if len(images)!=expected:raise Unsupported('Missing decoded samples')
    _check_pause(should_pause)
    return images


def extract(path, duration, offsets, *, should_pause=None, heartbeat=None, cache=CACHE):
    """Return all exact sampled JPEGs, or reject before any detection is emitted."""
    _check_pause(should_pause)
    if not math.isfinite(duration) or not 0<duration<=60 or not 0<len(offsets)<=64:
        raise Unsupported('Batch admission requires short finite duration and bounded samples')
    if not eligible_proxy(path,cache):raise Unsupported('Not an immutable derived fast preview')
    revision=_revision(path)
    command=['nice','-n','10','ffprobe','-v','error','-protocol_whitelist','file,pipe',
             '-threads','1','-select_streams','v:0','-show_frames','-show_packets',
             '-show_entries','frame=best_effort_timestamp_time:packet=pts_time:'
             'stream=codec_name,start_time,duration,time_base:format=start_time,duration',
             '-of','json',str(path)]
    raw=bounded_output(command,max_bytes=MAX_METADATA_BYTES,timeout=40,
                       should_pause=should_pause,heartbeat=heartbeat)
    try:metadata=json.loads(raw)
    except (ValueError,UnicodeError) as error:raise Unsupported('Invalid video metadata') from error
    try:plan=plan_from_metadata(metadata,offsets)
    except (AttributeError,KeyError,TypeError,ValueError,OverflowError) as error:
        raise Unsupported('Malformed timestamp metadata') from error
    if plan['duration']!=duration:raise Unsupported('Duration changed between probes')
    data=bounded_output(['nice','-n','10']+jpeg_command(path,plan=plan),
                        max_bytes=MAX_BATCH_BYTES,timeout=45,
                        should_pause=should_pause,heartbeat=heartbeat)
    images=split_verified_jpegs(data,len(offsets),should_pause=should_pause,heartbeat=heartbeat)
    if _revision(path)!=revision or not eligible_proxy(path,cache):
        raise Unsupported('Derived preview changed during extraction')
    _check_pause(should_pause)
    return images
