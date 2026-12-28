"""Timestamped H.264 packet copy to fragmented MP4. No image codec is run.

Matroska carries original microsecond packet times into the installed FFmpeg
stream-copy muxer. One packet of lookahead supplies its actual duration. SPS
metadata is corrected without changing encoded picture NAL units.
"""
import os
import select
import shutil
import subprocess
import threading
import time

import h264_wire

MAX_GAP_US = 10_000_000
METADATA_FILTER = ('h264_metadata=video_full_range_flag=1:colour_primaries=1:'
                   'transfer_characteristics=13:matrix_coefficients=6')


def _size(value):
    for count in range(1, 9):
        if value < (1 << (7 * count)) - 1:
            return ((1 << (7 * count)) | value).to_bytes(count, 'big')
    raise ValueError('Matroska element exceeds bound')


def element(identity, body):
    return bytes.fromhex(identity) + _size(len(body)) + body


def uint(identity, value):
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError('Invalid unsigned Matroska value')
    return element(identity, value.to_bytes(max(1, (value.bit_length() + 7) // 8), 'big'))


def signed(identity, value):
    for count in range(1, 9):
        if -(1 << (8 * count - 1)) <= value < (1 << (8 * count - 1)):
            return element(identity, value.to_bytes(count, 'big', signed=True))
    raise ValueError('Invalid Matroska reference')


def nals(data):
    starts = list(h264_wire.START_CODE.finditer(data))
    return [data[start.end():starts[index + 1].start() if index + 1 < len(starts) else len(data)]
            for index, start in enumerate(starts)]


def avcc(data):
    return b''.join(len(nal).to_bytes(4, 'big') + nal for nal in nals(data))


def codec_private(data):
    parts = nals(data)
    sps = [nal for nal in parts if nal[0] & 31 == 7]
    pps = [nal for nal in parts if nal[0] & 31 == 8]
    if not 1 <= len(sps) <= 31 or not 1 <= len(pps) <= 255 or len(sps[0]) < 4:
        raise ValueError('Missing AVC parameter sets')
    if any(len(nal) > 65535 for nal in sps + pps):
        raise ValueError('AVC parameter set exceeds bound')
    body = b'\x01' + sps[0][1:4] + b'\xff' + bytes([0xe0 | len(sps)])
    body += b''.join(len(nal).to_bytes(2, 'big') + nal for nal in sps)
    body += bytes([len(pps)]) + b''.join(len(nal).to_bytes(2, 'big') + nal for nal in pps)
    # The SPS remains authoritative for profile details; FFmpeg copies it and
    # adds only the specified sYCC metadata to the output AVC configuration.
    return body, tuple(sps), tuple(pps)


def matroska_header(width, height, private):
    if (type(width) is not int or type(height) is not int or width % 2 or height % 2
            or not 16 <= width <= 8192 or not 16 <= height <= 8192 or width * height > 16777216):
        raise ValueError('Invalid native preview dimensions')
    ebml = element('1a45dfa3', uint('4286', 1) + uint('42f7', 1) + uint('42f2', 4)
                   + uint('42f3', 8) + element('4282', b'matroska') + uint('4287', 4) + uint('4285', 2))
    info = element('1549a966', uint('2ad7b1', 1000) + element('4d80', b'CCC packet copy')
                   + element('5741', b'CCC packet copy'))
    colour = element('55b0', uint('55b1', 6) + uint('55b9', 2) + uint('55ba', 13) + uint('55bb', 1))
    video = element('e0', uint('b0', width) + uint('ba', height) + colour)
    track = element('ae', uint('d7', 1) + uint('73c5', 1) + uint('83', 1) + uint('9c', 0)
                    + element('86', b'V_MPEG4/ISO/AVC') + element('63a2', private) + video)
    return ebml + bytes.fromhex('1853806701ffffffffffffff') + info + element('1654ae6b', track)


def cluster(pts, duration, keyframe, data, previous_pts=None):
    if not 0 <= pts < 2**63 or not 1 <= duration <= MAX_GAP_US:
        raise ValueError('Invalid native packet time')
    block = element('a1', b'\x81\x00\x00\x00' + avcc(data))
    group = block + uint('9b', duration)
    if not keyframe:
        if previous_pts is None or previous_pts >= pts:
            raise ValueError('Missing native packet reference')
        group += signed('fb', previous_pts - pts)
    return element('1f43b675', uint('e7', pts) + element('a0', group))


def command(executable=None):
    return [executable or shutil.which('ffmpeg') or '/usr/bin/ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-nostdin', '-threads', '1', '-probesize', '65536', '-analyzeduration', '1', '-fpsprobesize', '0',
            '-f', 'matroska', '-i', 'pipe:0', '-map', '0:v:0', '-an', '-c:v', 'copy', '-copyts', '-copytb', '1',
            '-avoid_negative_ts', 'disabled', '-bsf:v', METADATA_FILTER, '-color_range', 'pc',
            '-color_primaries', 'bt709', '-color_trc', 'iec61966-2-1', '-colorspace', 'smpte170m',
            '-tag:v', 'avc1', '-video_track_timescale', '1000000', '-movflags',
            'empty_moov+default_base_moof+frag_keyframe', '-frag_duration', '100000',
            '-flush_packets', '1', '-f', 'mp4', 'pipe:1']


class Mux:
    def __init__(self, width, height, on_bytes, on_finish, popen=subprocess.Popen):
        self.width, self.height = width, height
        self.on_bytes, self.on_finish, self.popen = on_bytes, on_finish, popen
        self.process = self.reader = None
        self.closed = threading.Event()
        self.error, self.pending, self.previous, self.first_pts = None, None, None, None
        self.parameter_sets, self.last_duration = None, 1

    def _write(self, data):
        view = memoryview(data)
        deadline = time.monotonic() + 3
        while view:
            if self.closed.is_set() or self.error: raise OSError('Native mux is closed')
            try:
                written = (os.write(self.process.stdin.fileno(), view) if os.name == 'posix'
                           else self.process.stdin.write(view))
            except BlockingIOError:
                remaining = deadline-time.monotonic()
                if remaining <= 0: raise OSError('Native mux input stalled')
                select.select([], [self.process.stdin.fileno()], [], min(.2, remaining))
                continue
            if not written: raise OSError('Native mux input ended')
            view = view[written:]

    def _read(self):
        try:
            while not self.closed.is_set():
                chunk = self.process.stdout.read(65536)
                if not chunk: break
                self.on_bytes(chunk)
            if not self.closed.is_set(): self.on_finish()
        except Exception as error:
            self.error = error

    def push(self, sequence, pts_us, keyframe, data):
        if (type(sequence) is not int or not 0 <= sequence < 2**64
                or type(pts_us) is not int or not 0 <= pts_us < 2**64):
            raise ValueError('Invalid native sequence or timestamp')
        h264_wire.validate_access_unit(data, keyframe, first=self.pending is None and self.first_pts is None)
        if self.first_pts is None:
            private, sps, pps = codec_private(data)
            self.parameter_sets, self.first_pts = (sps, pps), pts_us
            args = command()
            if os.name == 'posix': args = ['/usr/bin/nice', '-n', '19'] + args
            self.process = self.popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, bufsize=0)
            if os.name == 'posix': os.set_blocking(self.process.stdin.fileno(), False)
            self.reader = threading.Thread(target=self._read, daemon=True, name='ccc-native-copy-mux')
            self.reader.start()
            self._write(matroska_header(self.width, self.height, private))
        if self.pending:
            old_sequence, old_pts, old_key, old_data = self.pending
            if sequence != old_sequence + 1 or not 0 < pts_us - old_pts <= MAX_GAP_US:
                raise ValueError('Native sequence or timestamp discontinuity')
            changed = nals(data)
            for kind, expected in ((7, self.parameter_sets[0]), (8, self.parameter_sets[1])):
                found = tuple(nal for nal in changed if nal[0] & 31 == kind)
                if found and found != expected: raise ValueError('Native parameter sets changed')
            duration = pts_us - old_pts
            self._write(cluster(old_pts - self.first_pts, duration, old_key, old_data, self.previous))
            self.previous, self.last_duration = old_pts - self.first_pts, duration
        self.pending = (sequence, pts_us, keyframe, data)

    def finish(self):
        if self.pending and not self.closed.is_set():
            _, pts, key, data = self.pending
            self._write(cluster(pts - self.first_pts, self.last_duration, key, data, self.previous))
            self.pending = None
        if self.process:
            self.process.stdin.close()
            try: self.process.wait(timeout=3)
            except subprocess.TimeoutExpired: self.close(); raise OSError('Native mux did not finish')
            if self.reader: self.reader.join(1)
            if self.process.returncode or self.error: raise OSError('Native packet mux failed')

    def close(self):
        self.closed.set()
        process = self.process
        if process:
            if process.poll() is None:
                process.terminate()
                try: process.wait(timeout=.5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try: process.wait(timeout=1)
                    except subprocess.TimeoutExpired: pass
            for stream in (process.stdin, process.stdout):
                try: stream.close()
                except OSError: pass
        if self.reader and self.reader is not threading.current_thread(): self.reader.join(.5)
        self.pending = None
