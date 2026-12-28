"""Persisted, camera-identity-scoped CSI output profiles (not sensor modes).

Only the existing capture owner applies changes. A last-good profile survives
restart; failed changes roll back without rewriting any other camera settings.
"""
import contextlib
import json
import math
import os
from pathlib import Path
import tempfile
import threading

try:
    import fcntl
except ImportError:  # Windows-side tests do not deploy this worker.
    fcntl = None

DATA = Path(os.environ.get('TCAMERA_DATA', '/var/lib/tcamera-hub'))
SETTINGS = DATA / 'camera-output.json'
LOCK = threading.RLock()
RECORDINGS = 0
LEGACY = {'width': 1640, 'height': 1232, 'fps': 6}
RATES = (5, 6, 10, 15, 20, 25, 30, 50, 60, 90, 120, 144)
try:
    BOOT_ID = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
except OSError:
    BOOT_ID = ''


def _read():
    try:
        if SETTINGS.is_symlink() or SETTINGS.stat().st_size > 65536:
            raise ValueError('Invalid output settings file')
        value = json.loads(SETTINGS.read_text())
        return value if isinstance(value, dict) and isinstance(value.get('profiles'), dict) else {'profiles': {}}
    except (OSError, ValueError, TypeError):
        return {'profiles': {}}


@contextlib.contextmanager
def _edit():
    DATA.mkdir(parents=True, exist_ok=True)
    with LOCK, (DATA / '.camera-output.lock').open('a+b') as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        value = _read()
        yield value
        fd, name = tempfile.mkstemp(prefix='.camera-output-', dir=DATA)
        try:
            with os.fdopen(fd, 'w') as out:
                json.dump(value, out, separators=(',', ':'))
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, SETTINGS)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def _sensor_modes(info):
    """Do not mistake the running sensor's current interval for its maximum.

    Some V4L2 drivers enumerate all intervals at the current capture rate.
    Retain genuinely reported modes for the same physical sensor and boot;
    neither another sensor nor a changed driver/boot inherits these limits.
    """
    modes = list(info.get('modes', []))
    cached = _read().get('sensorCapabilities', {})
    if BOOT_ID and cached.get('bootId') == BOOT_ID:
        saved = cached.get('cameras', {}).get(info.get('id'), [])
        if isinstance(saved, list) and saved: return saved[:96]
    return modes


def remember_modes(info):
    if not BOOT_ID or not info or info.get('backend') != 'libcamera':
        return
    cached = _read().get('sensorCapabilities', {})
    if cached.get('bootId') == BOOT_ID and cached.get('cameras', {}).get(info['id']):
        return
    modes = {}
    for mode in _sensor_modes(info):
        try:
            w, h, fps = int(mode['width']), int(mode['height']), float(mode.get('fps', 0))
            if 160 <= w <= 16384 and 120 <= h <= 16384 and math.isfinite(fps) and fps > 0:
                modes[w,h] = max(modes.get((w,h), 0), fps)
        except (KeyError, ValueError, TypeError, OverflowError): pass
    values = [dict(width=w,height=h,fps=fps) for (w,h),fps in sorted(modes.items())][:96]
    cached = _read().get('sensorCapabilities', {})
    if cached.get('bootId') == BOOT_ID and cached.get('cameras', {}).get(info['id']) == values:
        return
    with _edit() as data:
        cached = data.get('sensorCapabilities', {})
        if cached.get('bootId') != BOOT_ID: cached = {'bootId':BOOT_ID,'cameras':{}}
        cached['cameras'][info['id']] = values
        data['sensorCapabilities'] = cached


def options(info):
    if not info or info.get('backend') != 'libcamera':
        return []
    modes = []
    for mode in _sensor_modes(info):
        try:
            w, h, fps = int(mode['width']), int(mode['height']), float(mode.get('fps', 0))
            if 160 <= w <= 16384 and 120 <= h <= 16384 and math.isfinite(fps):
                modes.append((w, h, fps))
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    if not modes:
        return []
    full_w, full_h, _ = max(modes, key=lambda m: m[0] * m[1])
    sizes = {(w, h) for w, h, _ in modes}
    sizes.add((LEGACY['width'], LEGACY['height']))
    for width in (640, 960, 1280, 1920):
        if width <= full_w:
            sizes.add((width, max(120, round(width * full_h / full_w / 2) * 2)))
    result = []
    for w, h in sorted(sizes, key=lambda s: (s[0] * s[1], s)):
        if w > full_w or h > full_h or w % 2 or h % 2:
            continue
        rate = max((fps for mw, mh, fps in modes if mw >= w and mh >= h), default=0)
        # Presets are conveniences, never a software FPS ceiling. The only
        # upper bound comes from this camera's own reported sensor modes.
        maximum = rate if rate > 0 else None
        rates = [fps for fps in RATES if maximum is None or fps <= maximum]
        if maximum is not None and maximum not in rates:
            rates.append(maximum)
        if rates:
            result.append({'width': w, 'height': h, 'fps': sorted(rates), 'maxFps': maximum})
    return result


def validate(info, profile):
    if not isinstance(profile, dict) or set(profile) != {'width', 'height', 'fps'}:
        raise ValueError('Choose a resolution and target frame rate')
    if (any(type(profile[key]) is not int for key in ('width', 'height'))
            or type(profile['fps']) not in (int, float) or not math.isfinite(profile['fps']) or profile['fps'] <= 0):
        raise ValueError('Choose whole-number dimensions and a positive, finite frame rate')
    if not any(profile['width'] == mode['width'] and profile['height'] == mode['height']
               and (mode['maxFps'] is None or profile['fps'] <= mode['maxFps']) for mode in options(info)):
        raise ValueError('That output profile is not supported by this camera')
    return dict(profile)


def profile(info):
    entry = _read()['profiles'].get(info['id'], {})
    wanted = entry.get('desired', LEGACY) if isinstance(entry, dict) else LEGACY
    try:
        return validate(info, wanted)
    except ValueError:
        return dict(LEGACY)


def save(info, wanted):
    wanted = validate(info, wanted)
    with _edit() as data:
        previous = data['profiles'].get(info['id'], {})
        confirmed = previous.get('confirmed', LEGACY) if isinstance(previous, dict) else LEGACY
        data['profiles'][info['id']] = {'desired': wanted, 'confirmed': confirmed, 'error': ''}
    return wanted


def confirm(info, applied):
    # The default is deliberately not written on installation or first startup.
    if not SETTINGS.exists():
        return
    with _edit() as data:
        entry = data['profiles'].get(info['id'])
        if entry and entry.get('desired') == applied:
            entry['confirmed'] = dict(applied)


def reject(info, failed):
    if not SETTINGS.exists():
        return
    with _edit() as data:
        entry = data['profiles'].get(info['id'])
        if entry and entry.get('desired') == failed:
            entry['desired'] = entry.get('confirmed', dict(LEGACY))
            entry['error'] = 'The camera could not start that profile. Restored the last working settings.'


def state(info, actual=None):
    remember_modes(info)
    choices = options(info)
    if not choices:
        return {'available': False, 'error': 'Output controls require a detected CSI camera with known modes.'}
    entry = _read()['profiles'].get(info['id'], {})
    desired = profile(info)
    actual = actual or {}
    applied = (actual.get('cameraId') == info['id'] and all(
        actual.get(k) == desired[k] for k in ('width', 'height'))
        and actual.get('targetFps') == desired['fps'])
    return {'available': True, 'cameraId': info['id'], 'label': info.get('label', 'Camera'),
            'options': choices, 'desired': desired, 'actual': actual, 'applied': applied,
            'saved': bool(entry), 'error': entry.get('error', '') if isinstance(entry, dict) else '',
            'note': 'Applies to live video and new captures/recordings. Existing media is unchanged. '
                    'Changes wait for active native recordings to finish. Target FPS is not guaranteed.'}


@contextlib.contextmanager
def recording():
    global RECORDINGS
    with LOCK:
        RECORDINGS += 1
    try:
        yield
    finally:
        with LOCK:
            RECORDINGS -= 1


@contextlib.contextmanager
def switching():
    # Hold the same lock until the replacement stream is warm: a recording
    # cannot start between checking the count and stopping the old process.
    with LOCK:
        yield RECORDINGS == 0
