"""Capture-time CCC orientation. Originals and detector coordinates stay immutable.

CCC uses CSS rotate(angle) scale(x,y): mirror in sensor coordinates, THEN rotate
clockwise. Fit/cover is a viewport preference, never a destructive archive crop.
"""
import hashlib
import json
import math
from PIL import Image, ImageOps


def normalize(value, camera_id=None):
    if not isinstance(value, dict):
        raise ValueError('Camera orientation is unavailable')
    identity = str(value.get('cameraId') or '')
    if camera_id and identity != camera_id:
        raise ValueError('Orientation belongs to a different physical camera')
    angle = value.get('cameraRotation')
    if type(angle) not in (int, float) or not math.isfinite(angle) or not -359 <= angle <= 359:
        raise ValueError('Invalid camera rotation')
    if any(type(value.get(key)) is not bool for key in ('mirrorHorizontal', 'mirrorVertical')):
        raise ValueError('Invalid camera mirror settings')
    return dict(cameraId=identity, cameraRotation=int(angle) % 360,
                mirrorHorizontal=value['mirrorHorizontal'], mirrorVertical=value['mirrorVertical'])


def active(profile):
    return bool(profile and (profile['cameraRotation'] or profile['mirrorHorizontal'] or profile['mirrorVertical']))


def signature(profile):
    return hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:20]


def image(source, target, profile):
    with Image.open(source) as original:
        result = ImageOps.exif_transpose(original).convert('RGB')
        if profile['mirrorHorizontal']:
            result = ImageOps.mirror(result)
        if profile['mirrorVertical']:
            result = ImageOps.flip(result)
        angle = profile['cameraRotation']
        transpose = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                     270: Image.Transpose.ROTATE_90}
        if angle in transpose:
            result = result.transpose(transpose[angle])
        elif angle:
            result = result.rotate(-angle, resample=Image.Resampling.BICUBIC, expand=True)
        result.save(target, format='JPEG', quality=95, subsampling=0)


def video_filters(profile):
    filters = []
    if profile['mirrorHorizontal']:
        filters.append('hflip')
    if profile['mirrorVertical']:
        filters.append('vflip')
    angle = profile['cameraRotation']
    if angle == 90:
        filters.append('transpose=clock')
    elif angle == 180:
        filters.extend(('hflip', 'vflip'))
    elif angle == 270:
        filters.append('transpose=cclock')
    elif angle:
        radians = format(math.radians(angle), '.12f')
        filters.append(f'rotate={radians}:ow=rotw({radians}):oh=roth({radians}):c=black')
    # Padding (not resizing/cropping) allows odd camera sizes to encode as 4:2:0.
    filters.extend(('pad=ceil(iw/2)*2:ceil(ih/2)*2', 'setsar=1', 'format=yuv420p'))
    return ','.join(filters)


def box(box, profile, width=0, height=0):
    """Transform normalized detector rectangles; arbitrary rotation needs aspect."""
    if not active(profile):
        return box
    angle = profile['cameraRotation']
    if angle % 90 and not (width > 0 and height > 0):
        return None  # Never draw a guessed/misaligned detection.
    if not (width > 0 and height > 0):
        width = height = 1
    a = math.radians(angle); c = math.cos(a); s = math.sin(a)
    out_w = abs(c)*width + abs(s)*height
    out_h = abs(s)*width + abs(c)*height
    points = []
    for x in (box[0], box[2]):
        for y in (box[1], box[3]):
            px = (x-.5)*width*(-1 if profile['mirrorHorizontal'] else 1)
            py = (y-.5)*height*(-1 if profile['mirrorVertical'] else 1)
            points.append(((c*px-s*py)/out_w+.5, (s*px+c*py)/out_h+.5))
    return [round(max(0., min(1., v)), 6) for v in
            (min(p[0] for p in points), min(p[1] for p in points),
             max(p[0] for p in points), max(p[1] for p in points))]
