"""Bounded, view-scoped motion zones; no inference, I/O, or capture changes.

The caller supplies a small grayscale frame ALREADY transformed using the
capture-time camera orientation. A zone uses normalized coordinates in that
oriented image. The caller verifies ``viewBinding`` against the actual physical
camera pose/orientation before using this detector; an enabled but mismatched
view must pause zone capture, never silently use the legacy whole-image trigger.

``Detector.process`` accepts monotonic seconds. A camera/view change, motion,
frame-size change, or sampling gap establishes a new baseline and settles before
counting motion. ``confirmed`` describes current sustained motion; ``triggered``
also observes the zone cooldown. No object/person claim is made by this module.
"""
import math
import re
import statistics

VERSION = 1
MAX_ZONES = 8
MAX_GRID_PIXELS = 65536
MAX_SAMPLE_GAP_SECONDS = 5.0
CAMERA_ID = re.compile(r'[A-Za-z0-9_-]{1,100}')
ZONE_ID = re.compile(r'[A-Za-z0-9_-]{1,48}')
POSITION_ID = re.compile(r'[A-Za-z0-9_-]{1,96}')
ORIENTATION_KEY = re.compile(r'[A-Za-z0-9_.:-]{1,128}')


def _number(value, field, minimum, maximum, integer=False):
    if type(value) not in (int, float):
        raise ValueError(field + ' must be a finite number')
    if not minimum <= value <= maximum or not math.isfinite(value) or integer and int(value) != value:
        raise ValueError(field + ' is outside the supported range')
    return int(value) if integer else float(value)


def _boolean(value, field):
    if type(value) is not bool:
        raise ValueError(field + ' must be true or false')
    return value


def _mapping(value, field, allowed):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError('Invalid ' + field + ' fields')
    return value


def _text(value, field, maximum, pattern=None, allow_empty=False):
    if not isinstance(value, str):
        raise ValueError(field + ' must be text')
    value = value.strip()
    if not value and allow_empty:
        return ''
    if not 1 <= len(value) <= maximum or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('Invalid ' + field)
    if pattern and not pattern.fullmatch(value):
        raise ValueError('Invalid ' + field)
    return value


def normalize_policy(value, camera_id=None):
    """Validate a detector-only policy and return an independent canonical copy.

    ``None`` means unconfigured/off. Alert and recording/pre-roll options belong
    to the caller's outer policy and are intentionally rejected here.
    """
    if camera_id is not None:
        camera_id = _text(camera_id, 'cameraId', 100, CAMERA_ID)
    if value is None:
        value = {}
    value = _mapping(value, 'motion zone policy', (
        'version', 'cameraId', 'enabled', 'zones', 'settleSeconds',
        'brightnessCompensation', 'viewBinding'))
    if type(value.get('version', VERSION)) is not int or value.get('version', VERSION) != VERSION:
        raise ValueError('Unsupported motion zone policy version')
    identity = value.get('cameraId', camera_id or '')
    identity = _text(identity, 'cameraId', 100, CAMERA_ID, allow_empty=not value.get('enabled', False))
    if camera_id and identity != camera_id:
        raise ValueError('Motion zones belong to a different physical camera')
    enabled = _boolean(value.get('enabled', False), 'enabled')
    raw_zones = value.get('zones', [])
    if not isinstance(raw_zones, list) or len(raw_zones) > MAX_ZONES:
        raise ValueError('Use at most eight motion zones')
    zones, seen = [], set()
    for item in raw_zones:
        item = _mapping(item, 'motion zone', (
            'id', 'name', 'enabled', 'rect', 'thresholdPercent', 'pixelDelta',
            'confirmations', 'cooldownSeconds', 'minChangedCells'))
        zone_id = _text(item.get('id'), 'zone id', 48, ZONE_ID)
        if zone_id in seen:
            raise ValueError('Motion zone ids must be unique')
        seen.add(zone_id)
        rect = _mapping(item.get('rect'), 'zone rectangle', ('x', 'y', 'width', 'height'))
        if set(rect) != {'x', 'y', 'width', 'height'}:
            raise ValueError('A motion zone needs a complete rectangle')
        rect = {key: _number(rect[key], 'zone ' + key, .01 if key in ('width', 'height') else 0, 1)
                for key in ('x', 'y', 'width', 'height')}
        if rect['x'] + rect['width'] > 1 + 1e-9 or rect['y'] + rect['height'] > 1 + 1e-9:
            raise ValueError('Motion zone must stay inside the image')
        # Canonicalize harmless floating point sums at the right/bottom edge.
        rect['width'] = min(rect['width'], 1 - rect['x'])
        rect['height'] = min(rect['height'], 1 - rect['y'])
        zones.append(dict(
            id=zone_id, name=_text(item.get('name', zone_id), 'zone name', 64),
            enabled=_boolean(item.get('enabled', True), 'zone enabled'), rect=rect,
            thresholdPercent=_number(item.get('thresholdPercent', 2), 'zone sensitivity', .1, 100),
            pixelDelta=_number(item.get('pixelDelta', 18), 'zone pixel difference', 1, 128, integer=True),
            confirmations=_number(item.get('confirmations', 2), 'zone confirmations', 1, 8, integer=True),
            cooldownSeconds=_number(item.get('cooldownSeconds', 10), 'zone cooldown', 0, 3600),
            minChangedCells=_number(item.get('minChangedCells', 3), 'minimum changed cells', 1, 64, integer=True)))
    if enabled and (not identity or not any(zone['enabled'] for zone in zones)):
        raise ValueError('Enable at least one drawn zone before turning on zone detection')
    binding = _mapping(value.get('viewBinding', {}), 'zone view binding', (
        'positionId', 'pan', 'tilt', 'orientationKey'))
    pan = binding.get('pan')
    tilt = binding.get('tilt')
    if (pan is None) != (tilt is None):
        raise ValueError('A saved view requires both pan and tilt')
    binding = dict(
        positionId=_text(binding.get('positionId', ''), 'saved position id', 96, POSITION_ID, allow_empty=True),
        pan=None if pan is None else _number(pan, 'saved pan', 0, 1000, integer=True),
        tilt=None if tilt is None else _number(tilt, 'saved tilt', 0, 1000, integer=True),
        orientationKey=_text(binding.get('orientationKey', ''), 'orientation key', 128, ORIENTATION_KEY, allow_empty=True))
    return dict(version=VERSION, cameraId=identity, enabled=enabled, zones=zones,
                settleSeconds=_number(value.get('settleSeconds', 2), 'camera settling time', 0, 30),
                brightnessCompensation=_boolean(value.get('brightnessCompensation', True), 'brightness compensation'),
                viewBinding=binding)


def _gray(value, width, height):
    if (type(width) is not int or type(height) is not int or width < 1 or height < 1
            or width * height > MAX_GRID_PIXELS):
        raise ValueError('Invalid bounded motion grid')
    if not isinstance(value, (bytes, bytearray, memoryview, list, tuple)) or len(value) != width * height:
        raise ValueError('Motion grid does not match its dimensions')
    if isinstance(value, (list, tuple)) and any(type(item) is not int or not 0 <= item <= 255 for item in value):
        raise ValueError('Motion grid must contain 8-bit grayscale pixels')
    try:
        result = bytes(value)
    except (TypeError, ValueError):
        raise ValueError('Motion grid must contain 8-bit grayscale pixels') from None
    if len(result) != width * height:
        raise ValueError('Motion grid must contain 8-bit grayscale pixels')
    return result


def _bounds(rect, width, height):
    # Pixel centers decide membership, so a tiny rectangle does not silently
    # expand by a full surrounding row/column. Keep at least one bounded cell.
    left = max(0, min(width - 1, math.ceil(rect['x'] * width - .5)))
    top = max(0, min(height - 1, math.ceil(rect['y'] * height - .5)))
    right = max(left + 1, min(width, math.ceil((rect['x'] + rect['width']) * width - .5)))
    bottom = max(top + 1, min(height, math.ceil((rect['y'] + rect['height']) * height - .5)))
    return left, top, right, bottom


def _coherent_count(deltas, width, bounds, threshold, shift, minimum):
    left, top, right, bottom = bounds
    candidates = {y * width + x for y in range(top, bottom) for x in range(left, right)
                  if abs(deltas[y * width + x] - shift) >= threshold}
    if minimum == 1:
        return len(candidates)
    retained = 0
    while candidates:
        pending = [candidates.pop()]
        size = 0
        while pending:
            index = pending.pop()
            size += 1
            x, y = index % width, index // width
            neighbors = []
            if x > left: neighbors.append(index - 1)
            if x + 1 < right: neighbors.append(index + 1)
            if y > top: neighbors.append(index - width)
            if y + 1 < bottom: neighbors.append(index + width)
            for neighbor in neighbors:
                if neighbor in candidates:
                    candidates.remove(neighbor)
                    pending.append(neighbor)
        if size >= minimum:
            retained += size
    return retained


class Detector:
    """One bounded camera/view detector; keep the instance between samples."""
    def __init__(self, policy=None):
        self.policy = normalize_policy(policy)
        self._reset_all()

    def _reset_all(self):
        self._previous = None
        self._shape = None
        self._view_key = None
        self._previous_at = None
        self._settle_until = None
        self._states = {zone['id']: dict(hits=0, lastTrigger=None) for zone in self.policy['zones']}

    def reset(self):
        """Pause/re-enter after an unavailable or mismatched camera view.

        Existing cooldown stamps remain so a transient disconnect does not turn
        into repeated alerts. The next valid frame always warms a new baseline.
        """
        self._previous = None
        self._shape = None
        self._view_key = None
        self._previous_at = None
        self._settle_until = None
        for state in self._states.values():
            state['hits'] = 0

    def reconfigure(self, policy):
        """Identical saved-policy polling does not erase cooldown or history."""
        current = normalize_policy(policy)
        if current != self.policy:
            self.policy = current
            self._reset_all()

    def _result(self, ready=False, reason='', zones=None, shift=0):
        zones = zones or []
        triggered = [zone['id'] for zone in zones if zone['triggered']]
        return dict(configured=self.policy['enabled'], ready=ready, reason=reason,
                    # Summary percentages belong to the strongest active zone,
                    # not the entire frame. Each zone retains its own evidence.
                    changedPercent=max((zone['changedPercent'] for zone in zones), default=0.0),
                    rawChangedPercent=max((zone['rawChangedPercent'] for zone in zones), default=0.0),
                    brightnessShift=shift, zones=zones,
                    triggeredZones=triggered, triggered=bool(triggered))

    def _baseline(self, current, width, height, now, view_key, reason):
        self._previous = current
        self._shape = (width, height)
        self._view_key = view_key
        self._previous_at = now
        self._settle_until = now + self.policy['settleSeconds']
        for state in self._states.values():
            state['hits'] = 0
        return self._result(reason=reason)

    def process(self, gray, width, height, now, viewKey='', moving=False):
        """Compare one small oriented frame; a returned trigger never moves hardware."""
        now = _number(now, 'motion sample time', 0, 1e15)
        moving = _boolean(moving, 'camera moving')
        view_key = _text(viewKey, 'live view key', 256, allow_empty=True)
        current = _gray(gray, width, height)
        if not self.policy['enabled']:
            self._reset_all()
            return self._result(reason='Motion zones are off')
        if moving:
            return self._baseline(current, width, height, now, view_key, 'Camera is moving')
        if self._previous is None:
            return self._baseline(current, width, height, now, view_key, 'Establishing motion baseline')
        if view_key != self._view_key:
            return self._baseline(current, width, height, now, view_key, 'Settling after camera/view change')
        if self._shape != (width, height):
            return self._baseline(current, width, height, now, view_key, 'Camera frame dimensions changed')
        if now < self._previous_at:
            # A changed monotonic origin also invalidates old cooldown stamps.
            for state in self._states.values():state['lastTrigger'] = None
            return self._baseline(current, width, height, now, view_key, 'Motion clock changed; rebuilding baseline')
        if now == self._previous_at:
            return self._result(reason='Waiting for the next motion sample')
        if now - self._previous_at > MAX_SAMPLE_GAP_SECONDS:
            return self._baseline(current, width, height, now, view_key, 'Frame timing gap; rebuilding baseline')
        previous = self._previous
        self._previous, self._previous_at = current, now
        if now < self._settle_until:
            for state in self._states.values():state['hits'] = 0
            return self._result(reason='Settling after camera/view change')
        deltas = [a - b for a, b in zip(current, previous)]
        shift = statistics.median(deltas) if self.policy['brightnessCompensation'] else 0
        zones = []
        for zone in self.policy['zones']:
            state = self._states[zone['id']]
            if not zone['enabled']:
                state['hits'] = 0
                zones.append(dict(id=zone['id'], name=zone['name'], enabled=False,
                                  changedPercent=0.0, rawChangedPercent=0.0, changedCells=0,
                                  pixels=0, confirmations=0, confirmed=False, triggered=False))
                continue
            bounds = _bounds(zone['rect'], width, height)
            left, top, right, bottom = bounds
            pixels = (right - left) * (bottom - top)
            raw = sum(abs(deltas[y * width + x]) >= zone['pixelDelta']
                      for y in range(top, bottom) for x in range(left, right))
            changed = _coherent_count(deltas, width, bounds, zone['pixelDelta'], shift, zone['minChangedCells'])
            percent = changed * 100.0 / pixels
            state['hits'] = min(zone['confirmations'], state['hits'] + 1) if percent >= zone['thresholdPercent'] else 0
            confirmed = state['hits'] >= zone['confirmations']
            triggered = confirmed and (state['lastTrigger'] is None or now - state['lastTrigger'] >= zone['cooldownSeconds'])
            if triggered:
                state['lastTrigger'] = now
            zones.append(dict(id=zone['id'], name=zone['name'], enabled=True,
                              changedPercent=round(percent, 3), rawChangedPercent=round(raw * 100.0 / pixels, 3),
                              changedCells=changed, pixels=pixels, confirmations=state['hits'],
                              confirmed=confirmed, triggered=triggered))
        return self._result(ready=True, zones=zones, shift=shift)
