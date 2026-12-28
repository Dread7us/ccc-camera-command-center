"""Explicit event/pending-frame cleanup; callers hold the event-store lock.

No recursive removal, camera settings, live frames, health files or counters.
The durable cutoff also makes already-queued pre-cleanup triggers ineligible
to recreate their files after the cross-process lock is released.
"""
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

VERSION = 1
MARKER = '.pipeline-cleanup.json'
ARCHIVE = re.compile(
    r'(?:event-\d{6,16}|history-[0-9-]+)\.'
    r'(?:jpg|json|analysis\.json|companion\.(?:jpg|json|missed\.json|analysis\.json)|receiver\.jpg)'
    r'(?:\.incoming|\.tmp|\.[a-f0-9]{32}\.tmp)?', re.ASCII)
PENDING = re.compile(
    r'(?:\.urgent-event-\d{6,16}\.json(?:\.incoming)?|'
    r'\.trigger-frame-\d{10,16}(?:-[A-Za-z0-9-]+)?\.(?:jpg|json)(?:\.[a-f0-9]{32}\.tmp)?)', re.ASCII)


def trigger_current(directory, observed_epoch):
    marker = Path(directory) / MARKER
    try:
        descriptor = os.open(marker, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        return True
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096 or marker.is_symlink():
            raise OSError('Invalid cleanup cutoff')
        value = json.loads(os.read(descriptor, 4097))
        cutoff = value['cutoffEpoch']
        if type(cutoff) not in (int, float) or not math.isfinite(cutoff) or cutoff <= 0:
            raise ValueError('Invalid cutoff')
        return (type(observed_epoch) in (int, float) and math.isfinite(observed_epoch)
                and observed_epoch > cutoff)
    except (KeyError, ValueError, TypeError) as error:
        raise OSError('Invalid cleanup cutoff; pending-frame write refused') from error
    finally:
        os.close(descriptor)


def purge_events(directory, clock=time.time):
    """Remove only allowlisted regular files in one resolved events directory.

    This is a destructive primitive, not a dry-run API. Production callers
    require the existing explicit DELETE_ALL confirmation before invoking it.
    """
    root = Path(directory)
    if root.name != 'events' or root.is_symlink() or not root.is_dir():
        raise ValueError('Expected a real events directory')
    root = root.resolve(strict=True)
    selected = []
    with os.scandir(root) as entries:
        for entry in entries:
            archive = ARCHIVE.fullmatch(entry.name)
            pending = PENDING.fullmatch(entry.name)
            if not (archive or pending):
                continue
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                selected.append((entry.name, bool(archive)))
    cutoff = float(clock())
    if not math.isfinite(cutoff) or cutoff <= 0:
        raise ValueError('Invalid cleanup time')
    marker = root / MARKER
    if marker.is_symlink() or marker.exists() and not marker.is_file():
        raise OSError('Unsafe cleanup marker')
    descriptor, temporary = tempfile.mkstemp(prefix='.pipeline-cleanup-', dir=root)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(json.dumps({'version': VERSION, 'cutoffEpoch': cutoff}).encode())
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, marker)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    removed = pending_removed = 0
    for name, archive in selected:
        candidate = root / name
        try:
            # Never follow links introduced between inventory and removal.
            if not stat.S_ISREG(candidate.lstat().st_mode):
                continue
            candidate.unlink()
        except FileNotFoundError:
            continue
        if archive:
            removed += 1
        else:
            pending_removed += 1
    if os.name != 'nt':
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return {'files': removed, 'pipelineStages': pending_removed,
            'pipelineCleanupVersion': VERSION, 'nextArchiveIdPreserved': True}


# CM5 hub and companion are separate processes. Never hold this lock during
# network I/O or decoding; only protect event-file commits and explicit cleanup.
from contextlib import contextmanager
try:
    import fcntl
except ImportError:  # Offline Windows fixture tests only.
    fcntl = None


@contextmanager
def store_lock(directory):
    root = Path(directory)
    if root.name != 'events' or root.is_symlink() or not root.is_dir():
        raise ValueError('Expected a real events directory')
    descriptor = os.open(root / '.event-store.lock', os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError('Invalid event store lock')
        if fcntl is not None:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)
