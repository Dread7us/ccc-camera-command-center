"""Versioned, bounded encoded access units. Payload bytes are never rewritten."""
import re
import struct

MAGIC = b'CCH1'
VERSION = 1
CONTENT_TYPE = 'application/x-ccc-h264; version=1'
HEADER = struct.Struct('!4sBBHQQI')
MAX_AU = 16 * 1024 * 1024
START_CODE = re.compile(b'\x00\x00(?:\x00)?\x01')


def nal_types(data):
    if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_AU:
        raise ValueError('Invalid H.264 access unit size')
    starts = iter(START_CODE.finditer(data))
    first = next(starts, None)
    if first is None or first.start() != 0:
        raise ValueError('Expected Annex-B access unit')
    kinds = set()
    start = first
    count = 0
    while start is not None:
        count += 1
        if count > 4096: raise ValueError('Too many H.264 NAL units')
        following = next(starts, None)
        end = following.start() if following is not None else len(data)
        if start.end() >= end or data[start.end()] & 0x80:
            raise ValueError('Invalid H.264 NAL header')
        kind = data[start.end()] & 31
        if not 1 <= kind <= 23:
            raise ValueError('Invalid H.264 NAL type')
        kinds.add(kind)
        start = following
    return kinds


def validate_access_unit(data, keyframe, first=False):
    kinds = nal_types(data)
    if type(keyframe) is not bool or keyframe != (5 in kinds):
        raise ValueError('H.264 keyframe flag disagrees with payload')
    if not ({1, 5} & kinds):
        raise ValueError('H.264 access unit contains no picture')
    if first and not {5, 7, 8}.issubset(kinds):
        raise ValueError('New H.264 stream requires SPS, PPS and IDR')
    return kinds


def decode_header(header):
    if len(header) != HEADER.size:
        raise ValueError('Incomplete H.264 record header')
    magic, version, flags, reserved, sequence, pts_us, length = HEADER.unpack(header)
    if magic != MAGIC or version != VERSION or flags & ~1 or reserved or not 1 <= length <= MAX_AU:
        raise ValueError('Invalid H.264 record header')
    return sequence, pts_us, bool(flags & 1), length


def encode_record(sequence, pts_us, keyframe, data):
    if (type(sequence) is not int or not 0 <= sequence < 2**64
            or type(pts_us) is not int or not 0 <= pts_us < 2**64):
        raise ValueError('Invalid H.264 sequence or timestamp')
    validate_access_unit(data, keyframe)
    return HEADER.pack(MAGIC, VERSION, int(keyframe), 0, sequence, pts_us, len(data)) + data


def read_exact(stream, count):
    out = bytearray()
    while len(out) < count:
        part = stream.read(count-len(out))
        if not part:
            if not out: raise EOFError('H.264 stream ended')
            raise ValueError('Truncated H.264 record')
        out.extend(part)
    return bytes(out)


def read_record(stream):
    sequence, pts_us, keyframe, length = decode_header(read_exact(stream, HEADER.size))
    try:
        data = read_exact(stream, length)
    except EOFError as error:
        raise ValueError('Truncated H.264 record payload') from error
    validate_access_unit(data, keyframe)
    return sequence, pts_us, keyframe, data
