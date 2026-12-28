"""Decode selected independent JPEG packets together. All other inputs use existing seeks."""
import bisect
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import time
import coral_video_batch as batch


def plan(meta, duration, offsets, length):
    fmt = meta['format']
    stream, = meta['streams']
    packets = meta['packets']
    if (fmt['format_name'] != 'matroska,webm' or float(fmt['start_time']) != 0
            or abs(float(fmt['duration']) - duration) > 0.0001
            or stream['codec_name'] != 'mjpeg' or stream['pix_fmt'] != 'yuvj420p'
            or stream['avg_frame_rate'] != '30/1' or stream['width'] != 1920 or stream['height'] != 1080
            or float(stream['start_time']) != 0 or stream['time_base'] != '1/1000'
            or not 0 < len(packets) <= 2400 or not 1 <= len(offsets) <= 64):
        raise batch.Unsupported('Not a supported camera original')
    stamps = []
    ranges = []
    end = 0
    for p in packets:
        pos, size, stamp = int(p['pos']), int(p['size']), int(p['pts'])
        if (p['flags'] != 'K_' or p['dts'] != stamp or stamp < 0 or stamp >= duration * 1000
                or abs(stamp - len(stamps)*1000/30) > 1
                or (stamps and stamp <= stamps[-1]) or (not stamps and stamp)
                or size < 1024 or size > batch.MAX_JPEG_BYTES or pos < end or pos + 4 + size > length):
            raise batch.Unsupported('Unexpected independent packet layout')
        stamps.append(stamp)
        ranges.append((pos, size))
        end = pos + 4 + size
    indices = [bisect.bisect_left(stamps, round(float(f'{t:.3f}') * 1000)) for t in offsets]
    if sorted(set(indices)) != indices or indices[-1] >= len(stamps):
        raise batch.Unsupported('Ambiguous sample or held last frame')
    selected = [ranges[i] for i in indices]
    if sum(size for _, size in selected) > 24 * 1024**2:
        raise batch.Unsupported('Sample input over memory limit')
    return selected


def extract(path, duration, offsets, should_pause=None, heartbeat=None):
    path = Path(path)
    if (path.suffix.lower() != '.mkv' or not 0.25 < duration <= 60 or len(offsets) < 3
            or not math.isfinite(duration) or path.is_symlink()):
        return None
    try:
        with path.open('rb') as src:
            s = os.fstat(src.fileno())
            if not stat.S_ISREG(s.st_mode) or not 0 < s.st_size <= 256 * 1024**2:
                return None
            def fd_path(handle):
                return f'/proc/{os.getpid()}/fd/{handle.fileno()}'
            # A pipe can produce thousands of small chunks. Each full policy
            # check opens the catalog and validates the mount. Bound the poll
            # rate here only. Inference still checks at every sample.
            next_check = 0.0
            def cancelled():
                nonlocal next_check
                now = time.monotonic()
                if not should_pause or now < next_check:
                    return False
                next_check = now + 0.25
                return should_pause()
            def read(cmd, limit):
                if should_pause and should_pause():
                    raise batch.Interrupted('Yielding to foreground')
                return batch.bounded_output(cmd, max_bytes=limit, timeout=20,
                                            should_pause=cancelled, heartbeat=heartbeat)
            probe = ['nice','-n','10','ffprobe','-v','error','-show_entries',
                     'packet=pts,dts,flags,size,pos:stream=codec_name,pix_fmt,width,height,avg_frame_rate,start_time,time_base:format=duration,start_time,format_name',
                     '-of','json',fd_path(src)]
            packets = plan(json.loads(read(probe, 2*1024**2)), duration, offsets, s.st_size)
            with tempfile.TemporaryFile(dir='/dev/shm') as selected:
                for pos, size in packets:
                    if cancelled():
                        raise batch.Interrupted('Yielding to foreground')
                    data = os.pread(src.fileno(), size + 4, pos)
                    if (len(data) != size + 4 or data[0] != 0x81 or data[3] & 6
                            or data[4:6] != b'\xff\xd8' or data[-2:] != b'\xff\xd9'):
                        return None
                    selected.write(data[4:])
                selected.flush()
                cmd = ['nice','-n','10','ffmpeg','-nostdin','-hide_banner','-loglevel','error',
                       '-threads','1','-filter_threads','1','-f','mjpeg','-i',fd_path(selected),
                       '-frames:v',str(len(packets)),'-threads','1','-vf',
                       'scale=960:960:force_original_aspect_ratio=decrease','-q:v','4',
                       '-f','image2pipe','-vcodec','mjpeg','pipe:1']
                raw = read(cmd, batch.MAX_BATCH_BYTES)
            final = path.stat()
            if not os.path.samestat(s, final) or (s.st_size, s.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
                return None
            return batch.split_verified_jpegs(raw, len(packets), should_pause=cancelled, heartbeat=heartbeat)
    except batch.Interrupted:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, batch.Unsupported):
        return None
