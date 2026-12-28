"""Bounded event lookup and one-worker archive snapshots for camera portals."""
import json
from pathlib import Path
import threading
import time

MAX_RECENT = 32


def event_ids(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_RECENT * 17:
        raise ValueError('Invalid event index request')
    if not value:
        return []
    parts = value.split(',')
    if len(parts) > MAX_RECENT:
        raise ValueError('At most 32 recent events may be requested')
    if any(not item.isascii() or not item.isdigit() or not 0 < int(item) < 10**16 for item in parts):
        raise ValueError('Invalid event identity')
    return sorted(set(map(int, parts)))


def recent_index(directory, ids):
    """Only open the explicitly selected generations, never all history files."""
    if len(ids) > MAX_RECENT:
        raise ValueError('Too many recent events')
    items = []
    root = Path(directory)
    for event_id in sorted(set(ids)):
        if type(event_id) is not int or not 0 < event_id < 10**16:
            raise ValueError('Invalid event identity')
        candidate = root / f'event-{event_id:06d}.json'
        try:
            if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size > 256 * 1024:
                continue
            metadata = json.loads(candidate.read_text())
            if not isinstance(metadata, dict) or isinstance(metadata.get('event'), bool) or int(metadata.get('event', 0)) != event_id:
                continue  # A filename alone cannot substitute another generation.
            archive_id = int(metadata.get('archiveId', 0) or 0)
            items.append({'id': event_id, 'number': archive_id or event_id,
                          'archiveId': archive_id})
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return {'items': items}


class CachedArchive:
    """At most one indexer; HTTP threads return a small page or honest 202.

    The existing builder retains generation/migration rules. No camera or
    recording worker waits for it. Failed refreshes keep the last-known page
    explicitly stale instead of reporting a falsely empty archive.
    """
    def __init__(self, builder, ttl=30, clock=time.monotonic):
        self.builder, self.ttl, self.clock = builder, ttl, clock
        self.lock = threading.Lock()
        self.records = None
        self.updated = -float('inf')
        self.running = False
        self.error = ''
        self.retry_at = 0
        self.generation = 0
        self.drop_generation = 0

    def invalidate(self, drop=True):
        with self.lock:
            self.generation += 1
            if drop:
                self.records = None
                self.drop_generation = self.generation
            self.updated = -float('inf')
            self.retry_at = 0

    def _build(self, generation):
        try:
            records = self.builder()
            if not isinstance(records, list):
                raise ValueError('Invalid archive snapshot')
            with self.lock:
                if generation >= self.drop_generation:
                    self.records = records
                    # Frequent new captures may arrive during a slow index.
                    # Publish that valid snapshot as stale, rather than never
                    # showing history until the camera stops capturing.
                    self.updated = self.clock() if generation == self.generation else -float('inf')
                    self.error = ''
                self.retry_at = 0
        except Exception:
            with self.lock:
                self.error = 'Archive index refresh unavailable; retrying'
                self.retry_at = self.clock() + 5
        finally:
            with self.lock:
                self.running = False

    def page(self, offset=0, limit=24, refresh=False):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid archive page')
        if refresh:
            self.invalidate()
        with self.lock:
            stale = self.clock() - self.updated >= self.ttl
            if stale and not self.running and self.clock() >= self.retry_at:
                self.running = True
                threading.Thread(target=self._build, args=(self.generation,),
                                 daemon=True, name='portal-archive-index').start()
            if self.records is None:
                return (503 if self.error and not self.running else 202), {
                    'ready': False, 'indexing': self.running, 'retryAfterMs': 1500,
                    'offset': offset, 'limit': limit, 'items': [], 'total': None,
                    'error': self.error}
            return 200, {'ready': True, 'indexing': self.running, 'stale': stale,
                         'error': self.error, 'total': len(self.records),
                         'offset': offset, 'limit': limit,
                         'items': self.records[offset:offset + limit]}
