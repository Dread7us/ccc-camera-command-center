"""Capacity-driven, verified cloud offload through the existing lifecycle worker.

This monitor never unlinks media. It authorizes bounded native cloud-offload
manifests; the normal revision, protection, verification and journal checks still
own every local removal. Its settings are separate from scheduled file rules.
"""
import json
import os
import sqlite3
import time
import urllib.parse
import uuid

import lifecycle_archive as archive
import lifecycle_policy as policy
import library_items
from library_archive_emergency import MAX_WORKING_BYTES, ZIP_OVERHEAD
from library_lifecycle import get, put

GIB = 1024 ** 3
SETTINGS_KEY = 'space-guard-settings'
RUNTIME_KEY = 'space-guard-runtime'
TABLE = '''CREATE TABLE IF NOT EXISTS library_space_guard_plans(
    plan TEXT PRIMARY KEY, settings_hash TEXT NOT NULL, created REAL NOT NULL)'''
CHECK_SECONDS = 30
RETRY_SECONDS = 900
QUIET_SECONDS = 300
MAX_ITEMS = 256
MAX_BYTES = 8 * GIB


class SpaceGuard:
    def __init__(self, ns):
        self.ns = ns
        self.lifecycle = ns['library_lifecycle']
        self.last_check = 0
        self.claims = set()

    def capacity(self):
        with self.ns['external'](require_reserve=False) as root:
            volume = os.statvfs(root)
            return volume.f_bavail * volume.f_frsize, volume.f_blocks * volume.f_frsize

    def _defaults(self, db):
        destinations = get(db, 'destinations', [])
        preferred = next((d['id'] for d in destinations if d['id'] == 'google-drive-backup'), '')
        if not preferred and len(destinations) == 1:
            preferred = destinations[0]['id']
        return dict(enabled=True, minimumFreeGiB=50, destination=preferred)

    def settings(self, db=None):
        if db is None:
            with self.lifecycle.db() as connection:
                return self.settings(connection)
        return get(db, SETTINGS_KEY, self._defaults(db))

    @staticmethod
    def thresholds(settings, total):
        minimum = settings['minimumFreeGiB'] * GIB
        # Small recording volumes get a smaller buffer, never a target beyond
        # their size. The requested minimum itself must still fit the drive.
        buffer = min(25 * GIB, max(0, (total - minimum - GIB) // 3))
        # Make room for a sustained recording burst before the next transfer.
        # Leave a separate stop/start gap even on a nearly full small volume.
        room = max(0, total - minimum - GIB)
        lead = min(100 * GIB, max(buffer, total // 8), room // 2)
        return minimum, minimum + lead, minimum + lead + buffer

    @classmethod
    def continuous_limits(cls, settings, total):
        minimum, trigger, target = cls.thresholds(settings, total)
        margin = min(25 * GIB, trigger - minimum)
        return minimum + margin, min(target, minimum + 2 * margin)

    def continuous_hold(self, held):
        """Decide between segments. Never cancel a running clip or change policy."""
        if not self.ns['CFG'].get('central'):
            return ''
        try:
            settings = self.settings()
            if not settings['enabled'] or not settings.get('destination'):
                return ''
            free, total = self.capacity()
            pause, resume = self.continuous_limits(settings, total)
            if free <= pause or (held and free < resume):
                return (f'Continuous video paused to protect DVR space. '
                        f'It resumes at {resume/GIB:.1f} GiB free. Motion settings stay in effect.')
        except (OSError, sqlite3.Error, ValueError):
            return 'Continuous video paused until DVR space can be checked. Motion settings stay in effect.'
        return ''

    def save(self, value):
        if (not isinstance(value, dict) or set(value) != {'enabled', 'minimumFreeGiB', 'destination'}
                or type(value['enabled']) is not bool):
            raise ValueError('Choose whether space protection is on, its minimum free space and cloud destination')
        minimum = value['minimumFreeGiB']
        if type(minimum) is not int or not 1 <= minimum <= 16384:
            raise ValueError('Minimum free space must be a whole number from 1 to 16,384 GiB')
        if not isinstance(value['destination'], str) or value['destination'] and not policy.KEY.fullmatch(value['destination']):
            raise ValueError('Choose a saved cloud destination')
        if value['enabled']:
            _, total = self.capacity()
            if minimum * GIB >= total - GIB:
                raise ValueError('Choose a minimum smaller than the recording drive, leaving room for its safety buffer')
        with self.lifecycle.control, self.lifecycle.db() as db:
            destinations = {d['id']: d for d in get(db, 'destinations', [])}
            if value['destination'] and value['destination'] not in destinations:
                raise ValueError('Choose a saved cloud destination')
            if value['enabled'] and value['destination']:
                archive.destination(destinations[value['destination']])
            prior = self.settings(db)
            if prior != value:
                self._cancel(db, 'Space protection settings changed. Remaining originals are retained.')
                put(db, RUNTIME_KEY, dict(active=False, planId='', checkedEpoch=0))
            put(db, SETTINGS_KEY, value)
        self.claims.clear()
        self.last_check = 0
        return self.status()

    def _cancel(self, db, message):
        db.execute(TABLE)
        db.execute("UPDATE lifecycle_plans SET state='cancelled',message=? WHERE mode='space_guard' "
                   "AND state IN ('draft','waiting','running')", (message,))

    def pause(self, db):
        settings = self.settings(db)
        put(db, SETTINGS_KEY, dict(settings, enabled=False))
        put(db, RUNTIME_KEY, dict(active=False, planId='', checkedEpoch=time.time()))
        self.claims.clear()
        self.last_check = 0

    def is_plan(self, plan_id):
        with self.lifecycle.db() as db:
            db.execute(TABLE)
            return bool(db.execute('SELECT 1 FROM library_space_guard_plans WHERE plan=?', (plan_id,)).fetchone())

    def allowed(self, db, plan_id):
        """Called again by native current() immediately before local removal."""
        db.execute(TABLE)
        registration = db.execute('SELECT settings_hash FROM library_space_guard_plans WHERE plan=?', (plan_id,)).fetchone()
        settings = self.settings(db)
        if not registration or not settings['enabled'] or registration['settings_hash'] != policy.fingerprint(settings):
            return False
        runtime = get(db, RUNTIME_KEY, {})
        if not runtime.get('active') or runtime.get('planId') != plan_id:
            return False
        if runtime.get('nextAttemptEpoch', 0) > time.time():
            return False
        try:
            free, total = self.capacity()
        except OSError:
            return False
        return free < self.thresholds(settings, total)[2]

    def defer_item(self, plan_id, item):
        # Only the native worker executes files. Claiming exact revisions keeps
        # ordinary batches from preparing the same original while a guard item
        # is awaiting capacity; their reports later recognize its verified move.
        return self.identity(item['row']) in self.claims and item['rule']['id'] != 'automatic-space-protection'

    @staticmethod
    def identity(row):
        return row['camera'], row['id'], policy.fingerprint({k: row[k] for k in ('sha', 'bytes', 'mtime', 'path')})

    def relief_source_limit(self, free):
        # A normal reservation needs two source lengths above capture's floor.
        # In the emergency buffer allow member/manifest overhead, not oversized
        # files that would block the head of the single worker indefinitely.
        reserve = max(2 * GIB, int(self.ns['CFG'].get('reserveBytes', 2 * GIB)))
        emergency = max(1, MAX_WORKING_BYTES - 2 * ZIP_OVERHEAD)
        normal = max(0, (free - reserve) // 2 - ZIP_OVERHEAD)
        return max(emergency, normal)

    def relief_order(self, ordered):
        """Keep active recovery efficient until its free-space buffer is restored."""
        items = list(ordered)
        settings = self.settings()
        try:
            free, total = self.capacity()
        except OSError:
            return items
        if not settings['enabled'] or free >= self.thresholds(settings, total)[2]:
            return items
        limit = self.relief_source_limit(free)
        def key(entry):
            ordinal, item = entry
            row = item['row']
            fits_video = row['kind'] == 'videos' and 0 < row['bytes'] <= limit
            return (0 if fits_video else 2 if row['kind'] == 'videos' else 1,
                    -row['bytes'] if fits_video else 0, row['epoch'], ordinal)
        return sorted(items, key=key)

    def _selection(self, db, now, needed, *, relief_limit=None):
        protected = {(r['camera'], r['id'], r['sha']) for r in db.execute('SELECT * FROM lifecycle_protection')}
        recently_failed = set()
        for result in db.execute("""SELECT p.items,r.ordinal FROM lifecycle_results r
                JOIN library_space_guard_plans g ON g.plan=r.plan JOIN lifecycle_plans p ON p.id=r.plan
                WHERE r.state IN ('failed','retry') AND r.updated>?""", (now - RETRY_SECONDS,)):
            recently_failed.add(self.identity(json.loads(result['items'])[result['ordinal']]['row']))
        selected, size = [], 0
        with self.ns['external'](require_reserve=False) as root:
            order = 'epoch,camera,id'
            values = ()
            if relief_limit is not None:
                # Select oldest eligible videos first; the existing approved
                # batch can then free the most bytes per verified cloud action.
                # Unstageable videos follow small media until headroom returns.
                order = ("CASE WHEN kind='videos' AND bytes<=? THEN 0 "
                         "WHEN kind='videos' THEN 2 ELSE 1 END,epoch,camera,id")
                values = (relief_limit,)
            for raw in db.execute('SELECT * FROM files ORDER BY ' + order, values):
                row = dict(raw)
                modified = row['mtime'] / 1e9 if row['mtime'] > 1e12 else row['mtime']
                if (not policy.visible(row) or row['epoch'] <= 0 or row['epoch'] > now - QUIET_SECONDS
                        or modified > now - QUIET_SECONDS or not 0 < row['bytes'] <= MAX_BYTES
                        or (row['camera'], row['id'], row['sha']) in protected or self.identity(row) in recently_failed):
                    continue
                if selected and size + row['bytes'] > MAX_BYTES:
                    break
                try:
                    source, _ = library_items.checked_path(self.ns, root, row)
                    if source.stat().st_mtime > now - QUIET_SECONDS:
                        continue
                except (OSError, library_items.Refused):
                    continue
                selected.append(row)
                size += row['bytes']
                if len(selected) >= MAX_ITEMS or size >= needed:
                    break
        return selected

    def prepare(self, force=False):
        """One monitor pass, owned by Lifecycle.tick's existing worker lock."""
        if not self.ns['CFG'].get('central'):
            return
        now = time.time()
        if not force and now - self.last_check < CHECK_SECONDS:
            return
        self.last_check = now
        with self.lifecycle.control, self.lifecycle.db() as db:
            db.execute(TABLE)
            settings = self.settings(db)
            if settings['enabled'] and not settings['destination']:
                candidate = self._defaults(db)['destination']
                if candidate:
                    settings = dict(settings, destination=candidate)
                    put(db, SETTINGS_KEY, settings)
            # Save defaults once; a later Pause all cannot be undone by defaults.
            if get(db, SETTINGS_KEY, None) is None:
                put(db, SETTINGS_KEY, settings)
            runtime = get(db, RUNTIME_KEY, {})
            runtime['checkedEpoch'] = now
            if not settings['enabled']:
                self.claims.clear()
                put(db, RUNTIME_KEY, dict(runtime, active=False))
                return
            try:
                free, total = self.capacity()
            except OSError:
                self.claims.clear()
                put(db, RUNTIME_KEY, dict(runtime, error='The recording drive is unavailable. Originals are retained.'))
                return
            minimum, trigger, target = self.thresholds(settings, total)
            if minimum >= total - GIB:
                self.claims.clear()
                put(db, RUNTIME_KEY, dict(runtime, active=False))
                return
            active = runtime.get('active', False)
            if free >= target:
                self._cancel(db, 'Free-space buffer restored. Remaining originals stay on this drive.')
                self.claims.clear()
                put(db, RUNTIME_KEY, dict(runtime, active=False, error=''))
                return
            if not active and free >= trigger:
                self.claims.clear()
                put(db, RUNTIME_KEY, dict(runtime, active=False, error=''))
                return
            runtime['active'] = True
            if runtime.get('nextAttemptEpoch', 0) <= now:
                runtime['error'] = ''
            destinations = {d['id']: d for d in get(db, 'destinations', [])}
            destination = destinations.get(settings['destination'])
            if not destination:
                self.claims.clear()
                put(db, RUNTIME_KEY, runtime)
                return
            try:
                archive.destination(destination)
            except (ValueError, OSError):
                self.claims.clear()
                put(db, RUNTIME_KEY, dict(runtime, error='Reconnect the saved cloud destination to continue space protection.'))
                return
            current = db.execute('SELECT * FROM lifecycle_plans WHERE id=?', (runtime.get('planId', ''),)).fetchone()
            if current and current['state'] in ('waiting', 'running'):
                self.claims = {self.identity(i['row']) for i in json.loads(current['items'])}
                put(db, RUNTIME_KEY, runtime)
                return
            self.claims.clear()
            retry = get(db, 'cloud-authorization-retry', {}).get(settings['destination'], 0)
            if retry > now or runtime.get('nextAttemptEpoch', 0) > now:
                put(db, RUNTIME_KEY, runtime)
                return
            rows = self._selection(db, now, target - free,
                                   relief_limit=self.relief_source_limit(free) if free < target else None)
            if not rows:
                put(db, RUNTIME_KEY, dict(runtime, error='No eligible older, unprotected footage is available yet.', nextAttemptEpoch=now + CHECK_SECONDS))
                return
            config = get(db, 'config', dict(policy.DEFAULT))
            rule = dict(id='automatic-space-protection', name='Automatic space protection', enabled=True,
                        cameras=['*'], kinds=['photos', 'videos'], ageDays=1, fromDate='', toDate='',
                        capture='all', keepNewest=0, action='cloud_offload', format='zip', destination=settings['destination'],
                        removeOriginal=False, requireCloud=False)
            config = policy.validate(dict(config, rules=[rule]))
            items = [dict(row=row, rule=rule, ruleHash=policy.fingerprint(rule)) for row in rows]
            plan_id = uuid.uuid4().hex
            db.execute('INSERT INTO lifecycle_plans VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (plan_id, now, now, 0, policy.canonical(config), policy.fingerprint(config), 'waiting', 'space_guard',
                        policy.canonical(items), 'Automatic space protection: oldest footage moves only after full cloud verification.', ''))
            db.execute('INSERT INTO library_space_guard_plans VALUES(?,?,?)', (plan_id, policy.fingerprint(settings), now))
            self.claims = {self.identity(row) for row in rows}
            put(db, RUNTIME_KEY, dict(runtime, planId=plan_id, nextAttemptEpoch=0))

    def failed(self, plan_id):
        """A provider/storage failure cools down this monitor across restarts."""
        with self.lifecycle.db() as db:
            runtime = get(db, RUNTIME_KEY, {})
            if runtime.get('planId') == plan_id:
                put(db, RUNTIME_KEY, dict(runtime, nextAttemptEpoch=time.time() + RETRY_SECONDS,
                    error='Cloud offload could not be verified. Keeping local footage and retrying in 15 minutes.'))

    def status(self):
        with self.lifecycle.db() as db:
            db.execute(TABLE)
            settings = self.settings(db)
            runtime = get(db, RUNTIME_KEY, {})
            destinations = [dict(id=d['id'], name=d['name'], folder=d['folder']) for d in get(db, 'destinations', [])]
            authorization = get(db, 'cloud-authorization-retry', {}).get(settings['destination'], 0)
            plan = db.execute('SELECT * FROM lifecycle_plans WHERE id=?', (runtime.get('planId', ''),)).fetchone()
            job = None
            if plan:
                counts = dict(db.execute("""SELECT coalesce(sum(state='complete'),0) completed,
                    coalesce(sum(state='skipped'),0) skipped,coalesce(sum(state='failed'),0) failed,
                    coalesce(sum(freed),0) freedBytes FROM lifecycle_results WHERE plan=?""", (plan['id'],)).fetchone())
                items = json.loads(plan['items'])
                job = dict(id=plan['id'], total=len(items), bytes=sum(i['row']['bytes'] for i in items),
                           state=plan['state'], reportUrl='/library-workflows#reports', **counts)
        result = dict(settings=settings, destinations=destinations, checkedEpoch=runtime.get('checkedEpoch'),
                      nextCheckEpoch=(runtime.get('checkedEpoch') or time.time()) + CHECK_SECONDS,
                      dailyLimitBypass=True, job=job)
        try:
            free, total = self.capacity()
        except OSError:
            return dict(result, state='unavailable', message='The recording drive is unavailable. Originals are retained.',
                        freeBytes=None, totalBytes=None, minimumBytes=settings['minimumFreeGiB'] * GIB,
                        triggerBytes=None, targetBytes=None, minimumAtRisk=False)
        minimum, trigger, target = self.thresholds(settings, total)
        result.update(freeBytes=free, totalBytes=total, minimumBytes=minimum,
                      triggerBytes=trigger, targetBytes=target, minimumAtRisk=free < minimum)
        state, message = 'monitoring', 'Watching free space. Older footage will move before the safety minimum is reached.'
        if not settings['enabled']:
            state, message = 'disabled', 'Automatic space protection is off. Existing cloud copies are kept.'
        elif minimum >= total - GIB:
            state, message = 'insufficient-capacity', 'This minimum does not fit the recording drive. Choose a smaller minimum or a larger drive.'
        elif not any(d['id'] == settings['destination'] for d in destinations):
            state, message = 'needs-destination', 'Choose a connected cloud destination to protect recording space.'
        elif authorization > time.time() or runtime.get('error', '').startswith('Reconnect'):
            state, message = 'reconnecting', 'Reconnect your cloud account. Local recordings are kept until cloud verification succeeds.'
            result['reconnectUrl'] = '/library-workflows?' + urllib.parse.urlencode({'reconnect': settings['destination']}) + '#cloud'
        elif runtime.get('active'):
            state = 'offloading' if job and job['state'] in ('waiting', 'running') else 'waiting'
            message = 'Moving the oldest eligible footage to verified cloud storage to rebuild the free-space buffer.'
            if free < minimum:
                message = 'Moving larger eligible older videos first to restore recording space; every cloud copy is fully verified.'
            if runtime.get('error'):
                state, message = 'waiting', runtime['error']
            if runtime.get('nextAttemptEpoch', 0) > time.time():
                state = 'waiting'
                result['nextCheckEpoch'] = runtime['nextAttemptEpoch']
            wait = self.lifecycle.batch_waits.get(job['id'], {}) if job else {}
            if wait.get('reason'):
                state, message = 'waiting', wait['reason']
        if settings['enabled'] and settings.get('destination') and minimum < total - GIB:
            pause, resume = self.continuous_limits(settings, total)
            result.update(continuousPauseBytes=pause, continuousResumeBytes=resume)
            message += (f' Continuous video pauses at {pause/GIB:.1f} GiB free and resumes at '
                        f'{resume/GIB:.1f} GiB. Motion settings stay in effect.')
        processing = self.lifecycle.processing_status()
        if job and processing.get('batchId') == job['id']:
            result['processing'] = processing
        return dict(result, state=state, message=message)


def install(handler, ns):
    guard = SpaceGuard(ns)
    ns['library_space_guard'] = guard
    old_get, old_post = handler.do_GET, handler.do_POST

    def route(request):
        value = urllib.parse.urlsplit(request.path).path
        prefix = ns['CFG'].get('publicPath', '')
        return value[len(prefix):] if prefix and value.startswith(prefix + '/') else value

    def read(request):
        if route(request) != '/library/space-guard':
            return old_get(request)
        if not ns['CFG'].get('central'):
            return request.json({'error': 'Space protection is hosted by the main Library'}, 404)
        try:
            return request.json(guard.status())
        except (OSError, sqlite3.Error, ValueError):
            return request.json({'error': 'Space protection status is temporarily unavailable. Retry shortly.'}, 503)

    def write(request):
        if route(request) != '/library/space-guard':
            return old_post(request)
        if not ns['CFG'].get('central'):
            return request.json({'error': 'Space protection is hosted by the main Library'}, 404)
        if not ns['_same_site_json_request'](request.headers):
            return request.json({'error': 'Same-site JSON required'}, 403)
        try:
            size = int(request.headers.get('Content-Length', '0'))
            if not 1 <= size <= 4096:
                raise ValueError('The settings request is too large')
            return request.json(guard.save(json.loads(request.rfile.read(size))))
        except (ValueError, TypeError) as error:
            return request.json({'error': str(error)[:240]}, 400)
        except (OSError, sqlite3.Error):
            return request.json({'error': 'The recording drive is unavailable. Settings were not changed.'}, 503)

    handler.do_GET, handler.do_POST = read, write
