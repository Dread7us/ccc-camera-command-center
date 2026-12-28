"""Review-bound retention, protected media, archives, cloud receipts and Trash.

Scheduled rules are disabled on first install; capacity protection is separate.
Exact source revisions are frozen before work. No network/encoding work holds the Library mutex. Every
destructive step rechecks approval, protection, source identity and the drive.
"""
import contextlib
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.parse
import uuid
import zipfile
from datetime import datetime, time as day_time, timedelta
from pathlib import Path

import library_items
import lifecycle_archive as archive
import lifecycle_policy as policy
import library_archive_pool
import library_playback_cache
import library_storage_overview

TABLES = ('media_analysis', 'media_source_analysis', 'media_orientation', 'media_properties', 'coral_requests')
MAX_BODY = 128 * 1024
CLOUD_AUTHORIZATION_RETRY_SECONDS = 5 * 60
CLOUD_AUTHORIZATION_RETRY_KEY = 'cloud-authorization-retry'
LOW_DVR_FREE_FRACTION = 0.10


def ensure(db):
    library_items.ensure(db)
    db.executescript('''
    CREATE TABLE IF NOT EXISTS lifecycle_settings(key TEXT PRIMARY KEY,payload TEXT);
    CREATE TABLE IF NOT EXISTS lifecycle_plans(id TEXT PRIMARY KEY,created REAL,not_before REAL,expires REAL,
      config TEXT,config_hash TEXT,state TEXT,mode TEXT,items TEXT,message TEXT,last_day TEXT);
    CREATE TABLE IF NOT EXISTS lifecycle_results(plan TEXT,ordinal INTEGER,camera TEXT,id TEXT,rule_hash TEXT,
      state TEXT,updated REAL,bytes INTEGER,artifact_bytes INTEGER,freed INTEGER,message TEXT,artifact TEXT,
      receipt TEXT,attempts INTEGER DEFAULT 0,PRIMARY KEY(plan,ordinal));
    CREATE INDEX IF NOT EXISTS lifecycle_done ON lifecycle_results(camera,id,rule_hash,state);
    CREATE INDEX IF NOT EXISTS lifecycle_results_updated ON lifecycle_results(updated);
    CREATE TABLE IF NOT EXISTS lifecycle_protection(camera TEXT,id TEXT,sha TEXT,created REAL,PRIMARY KEY(camera,id));
    CREATE TABLE IF NOT EXISTS lifecycle_hidden_plans(plan TEXT PRIMARY KEY,hidden REAL);
    CREATE TABLE IF NOT EXISTS lifecycle_trash(id TEXT PRIMARY KEY,created REAL,expires REAL,state TEXT,
      snapshot TEXT,plan TEXT,ordinal INTEGER,message TEXT);
    ''')


def put(db, key, value):
    db.execute('INSERT OR REPLACE INTO lifecycle_settings VALUES(?,?)', (key, policy.canonical(value)))


def get(db, key, default):
    row = db.execute('SELECT payload FROM lifecycle_settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def item_key(row):
    return {k: row[k] for k in ('camera', 'id', 'sha', 'bytes')}


def sync_directory(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def revision(row):
    return tuple(str(row[k]) for k in ('camera', 'id', 'sha', 'bytes', 'mtime', 'path'))


def safe_dir(root, parts):
    target = root
    for part in parts:
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', part) or part in ('.', '..'):
            raise OSError('Unsafe generated archive directory')
        target = target / part
        if target.is_symlink():
            raise OSError('Unsafe archive directory')
        target.mkdir(mode=0o750, exist_ok=True)
    return target


class Lifecycle:
    def __init__(self, ns):
        self.ns = ns
        self.control = threading.RLock()
        self.work = threading.Lock()
        self.message = 'Automatic workflows are off. Nothing is deleted or uploaded by default.'
        self.active_item = None
        self.batch_waits = {}
        self.manifest_counts = {}
        self.initialized = False
        self.restore_slots = threading.BoundedSemaphore(1)

    @contextlib.contextmanager
    def db(self):
        with self.ns['database']() as db:
            ensure(db)
            yield db

    def settings(self):
        with self.db() as db:
            return get(db, 'config', dict(policy.DEFAULT)), bool(get(db, 'enabled', False))

    def destinations(self):
        with self.db() as db:
            return get(db, 'destinations', [])

    def validate_connections(self, config):
        saved = {x['id']: x for x in self.destinations()}
        for rule in config['rules']:
            if rule['enabled'] and rule['action'].startswith('cloud'):
                if rule['destination'] not in saved:
                    raise ValueError('Connect the selected cloud destination before activating this rule')
                archive.destination(saved[rule['destination']])

    def plan(self, value, *, mode='review', now=None):
        config = policy.validate(value)
        now = time.time() if now is None else now
        with self.db() as db:
            rows = [dict(r) for r in db.execute('SELECT * FROM files ORDER BY epoch DESC,camera,id') if policy.visible(r)]
            if len(rows) > 100000:
                raise ValueError('This Library requires a larger reviewed-plan limit; nothing was scheduled')
            protected = {(r['camera'], r['id'], r['sha']) for r in db.execute('SELECT * FROM lifecycle_protection')}
            done = {(r['camera'], r['id'], r['rule_hash'], json.loads(r['artifact']).get('sourceRevision'))
                    for r in db.execute("SELECT camera,id,rule_hash,artifact FROM lifecycle_results WHERE state='complete'")}
            active = set()
            for old in db.execute("SELECT id,items FROM lifecycle_plans WHERE config_hash=? AND state IN ('pending_review','waiting','running')", (policy.fingerprint(config),)):
                complete = {r[0] for r in db.execute("SELECT ordinal FROM lifecycle_results WHERE plan=? AND state IN ('complete','skipped','failed')", (old['id'],))}
                for index, item in enumerate(json.loads(old['items'])):
                    if index not in complete:
                        active.add((item['row']['camera'], item['row']['id']))
            items = []; ranks = {}; skipped = 0
            for row in rows:
                group = row['camera'], row['kind']; ranks[group] = ranks.get(group, 0) + 1
                if (row['camera'], row['id'], row['sha']) in protected:
                    skipped += 1; continue
                if (row['camera'], row['id']) in active:
                    continue
                for rule in config['rules']:
                    rule_hash = policy.fingerprint(rule)
                    if ((row['camera'], row['id'], rule_hash, policy.fingerprint(revision(row))) not in done
                            and policy.matches(row, rule, now, ranks[group])):
                        items.append(dict(row=row, rule=rule, ruleHash=rule_hash)); break
            # Stable oldest-first execution does not change a reviewed selection.
            items.sort(key=lambda item: (item['row']['epoch'], item['row']['camera'], item['row']['id']))
            plan_id = uuid.uuid4().hex
            state = 'draft' if mode == 'review' else 'pending_review' if config['reviewEveryBatch'] else 'waiting'
            db.execute('INSERT INTO lifecycle_plans VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (plan_id, now, now + config['warningHours'] * 3600, now + 1800 if mode == 'review' else 0, policy.canonical(config),
                 policy.fingerprint(config), state, mode,
                 policy.canonical(items), 'Review the exact items before activation.' if mode == 'review' else 'Advance warning: this batch is waiting before any action.', ''))
            return dict(id=plan_id, createdEpoch=now, notBefore=now + config['warningHours'] * 3600,
                        expiresEpoch=now + 1800, count=len(items), bytes=sum(x['row']['bytes'] for x in items),
                        destructive=sum(policy.destructive(x['rule']) for x in items), protectedSkipped=skipped,
                        configHash=policy.fingerprint(config), state=state)

    def plan_detail(self, plan_id, offset=0, limit=50):
        with self.db() as db:
            plan = db.execute('SELECT * FROM lifecycle_plans WHERE id=?', (plan_id,)).fetchone()
            if not plan:
                raise ValueError('Reviewed batch not found')
            items = json.loads(plan['items'])
            results = {r['ordinal']: dict(r) for r in db.execute('SELECT * FROM lifecycle_results WHERE plan=?', (plan_id,))}
            public = []
            for index in range(offset, min(len(items), offset + limit)):
                item = items[index]; row = item['row']; rule = item['rule']; result = results.get(index, {})
                public.append(dict(ordinal=index, **item_key(row), name=row['name'], kind=row['kind'], epoch=row['epoch'],
                    rule=rule['name'], action=rule['action'], format=rule['format'], destination=rule['destination'],
                    removesOriginal=policy.destructive(rule), state=result.get('state', 'waiting'),
                    message=result.get('message', ''), artifactBytes=result.get('artifact_bytes', 0), freedBytes=result.get('freed', 0)))
            return dict(id=plan_id, state=plan['state'], message=plan['message'], mode=plan['mode'],
                        count=len(items), bytes=sum(x['row']['bytes'] for x in items), offset=offset, items=public,
                        offloadCount=sum(x['rule']['action'] == 'cloud_offload' for x in items),
                        createdEpoch=plan['created'], notBefore=plan['not_before'], expiresEpoch=plan['expires'],
                        config=json.loads(plan['config']))

    def approve(self, plan_id, confirmed, once=False, cloud_only_confirmed=False, start_now=False):
        if confirmed is not True:
            raise ValueError('Review and explicitly confirm the exact batch first')
        if type(once) is not bool or type(start_now) is not bool or once and start_now:
            raise ValueError('Choose run once, schedule only, or run now and schedule')
        with self.control, self.db() as db:
            row = db.execute('SELECT * FROM lifecycle_plans WHERE id=?', (plan_id,)).fetchone()
            if not row or row['state'] not in ('draft', 'pending_review') or row['expires'] and row['expires'] < time.time():
                raise ValueError('Review expired or already used. Generate a fresh preview; nothing was activated.')
            config = policy.validate(json.loads(row['config'])); self.validate_connections(config)
            if any(r['enabled'] and r['action'] == 'cloud_offload' for r in config['rules']) and cloud_only_confirmed is not True:
                raise ValueError('Confirm that verified cloud archives will replace local originals immediately, without recoverable Trash')
            if not any(r['enabled'] for r in config['rules']):
                raise ValueError('Add at least one enabled rule before activation')
            db.execute('DELETE FROM lifecycle_hidden_plans WHERE plan=?', (plan_id,))
            if not once:
                put(db, 'config', config); put(db, 'enabled', True)
                put(db, 'lastScheduled', policy.local_now(config).date().isoformat())
                db.execute("UPDATE lifecycle_plans SET state='cancelled',message='Superseded by a newly reviewed policy.' WHERE mode='scheduled' AND config_hash!=? AND state IN ('pending_review','waiting','running')", (policy.fingerprint(config),))
            db.execute("UPDATE lifecycle_plans SET state='waiting',mode=?,not_before=?,message=? WHERE id=?",
                ('once' if once else 'scheduled', time.time() if once or start_now else time.time() + config['warningHours'] * 3600,
                 'Explicitly approved one-time batch.' if once else
                 'Reviewed batch approved to start now; the same rules are enabled for future scheduled batches.' if start_now else
                 'Activated with advance warning. Pause to stop future actions.', plan_id))
        return {'enabled': not once, 'id': plan_id, 'state': 'waiting', 'startsNow': once or start_now, 'recurring': not once}

    def allowed(self, db, plan_id):
        plan = db.execute('SELECT state,mode,config_hash FROM lifecycle_plans WHERE id=?', (plan_id,)).fetchone()
        if plan and plan['mode'] == 'space_guard':
            guard = self.ns.get('library_space_guard')
            return bool(plan['state'] in ('waiting', 'running') and guard and guard.allowed(db, plan_id))
        return bool(plan and plan['state'] in ('waiting', 'running') and
                    (plan['mode'] == 'once' or get(db, 'enabled', False) and
                     policy.fingerprint(get(db, 'config', dict(policy.DEFAULT))) == plan['config_hash']))

    def history_visibility(self, plan_id, hidden, confirmed):
        """Remove a report from the list, retaining backup receipts and recovery."""
        if confirmed is not True or type(hidden) is not bool:
            raise ValueError('Confirm the report-list change')
        with self.control, self.db() as db:
            plan = db.execute('SELECT state FROM lifecycle_plans WHERE id=?', (plan_id,)).fetchone()
            if not plan:
                raise ValueError('Batch not found')
            if plan['state'] not in ('draft', 'complete', 'cancelled'):
                raise ValueError('Stop the active batch before removing its report')
            if hidden:
                db.execute('INSERT OR REPLACE INTO lifecycle_hidden_plans VALUES(?,?)', (plan_id, time.time()))
            else:
                db.execute('DELETE FROM lifecycle_hidden_plans WHERE plan=?', (plan_id,))
        return dict(hidden=hidden, message='Report removed from the list. Media, cloud receipts and recovery records are preserved.' if hidden else 'Report restored to the list.')

    def start_queued_now(self, plan_id, confirmed, immediate_confirmed):
        if confirmed is not True or immediate_confirmed is not True:
            raise ValueError('Confirm starting this already-approved batch immediately')
        with self.control, self.db() as db:
            row = db.execute('SELECT * FROM lifecycle_plans WHERE id=?', (plan_id,)).fetchone()
            if not row or row['state'] != 'waiting' or not self.allowed(db, plan_id):
                raise ValueError('Only an approved, authorized queued batch can start now')
            db.execute("UPDATE lifecycle_plans SET not_before=?,message='Approved warning delay skipped for this batch only. Future schedules are unchanged.' WHERE id=?", (time.time(), plan_id))
        return dict(id=plan_id, startsNow=True, message='This batch can start now. Daily budgets, capacity checks and cloud verification still apply.')

    def pause(self, include_space_guard=True):
        with self.control, self.db() as db:
            put(db, 'enabled', False)
            guard = self.ns.get('library_space_guard')
            if guard and include_space_guard:
                guard.pause(db)
            db.execute("UPDATE lifecycle_plans SET state='cancelled',message='Paused by the user; no further source removals.' "
                       "WHERE state IN ('pending_review','waiting','running') AND (? OR mode!='space_guard')", (include_space_guard,))
        self.message = 'Paused. Transfers may finish but cannot start new source removals. An already-committed local removal finishes safely, including after a restart.'
        return {'enabled': False, 'message': self.message}

    def protect(self, items, enabled):
        if type(enabled) is not bool or not isinstance(items, list) or not 1 <= len(items) <= 500:
            raise ValueError('Choose up to 500 Library items')
        with self.control, self.db() as db:
            rows = []
            for item in items:
                key = library_items.identity(item)
                row = db.execute('SELECT * FROM files WHERE camera=? AND id=?', key).fetchone()
                if not row or not policy.visible(row) or row['sha'] != item.get('sha') or row['bytes'] != item.get('bytes'):
                    raise ValueError('A selected item changed; refresh before changing protection')
                rows.append(row)
            for row in rows:
                if enabled:
                    db.execute('INSERT OR REPLACE INTO lifecycle_protection VALUES(?,?,?,?)', (row['camera'], row['id'], row['sha'], time.time()))
                else:
                    db.execute('DELETE FROM lifecycle_protection WHERE camera=? AND id=? AND sha=?', (row['camera'], row['id'], row['sha']))
        return {'protected': enabled, 'items': len(items)}

    def current(self, db, expected, plan_id=None):
        row = db.execute('SELECT * FROM files WHERE camera=? AND id=?', (expected['camera'], expected['id'])).fetchone()
        if not row or revision(row) != revision(expected):
            raise library_items.Refused('Source revision changed or was deleted; original not touched')
        if db.execute('SELECT 1 FROM lifecycle_protection WHERE camera=? AND id=? AND sha=?',
                      (row['camera'], row['id'], row['sha'])).fetchone():
            raise library_items.Refused('Protected item skipped')
        if plan_id and not self.allowed(db, plan_id):
            raise library_items.Refused('Workflow paused or changed; original retained')
        return row

    def family(self, db, row):
        stem = Path(row['name']).stem
        names = [stem + x for x in ('.json', '.analysis.json', '.companion.json', '.companion.analysis.json')]
        folder = row['path'].rsplit('/', 1)[0]
        candidates = db.execute('SELECT * FROM files WHERE camera=? AND kind=? AND name IN (?,?,?,?)', (row['camera'], row['kind'], *names)).fetchall()
        candidates = [r for r in candidates if r['path'].rsplit('/', 1)[0] == folder]
        # Event counters can repeat, and legacy analysis JSONs can have several
        # indexed revisions. Never package/delete a different date's metadata
        # or guess which ambiguous sidecar belongs to this exact original.
        counts = {name: sum(r['name'] == name for r in candidates) for name in names}
        related = [r for r in candidates if counts[r['name']] == 1]
        # Never remove a shared sidecar belonging to an unselected sibling JPG/JPEG.
        siblings = db.execute('SELECT id,path FROM files WHERE camera=? AND kind=? AND name IN (?,?) AND id!=?',
            (row['camera'], row['kind'], stem + '.jpg', stem + '.jpeg', row['id'])).fetchall()
        siblings = [r for r in siblings if r['path'].rsplit('/', 1)[0] == folder]
        return [row] if siblings else [*related, row]

    def snapshot(self, db, rows):
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        metadata = {}
        for table in TABLES:
            if table in tables:
                metadata[table] = [dict(record) for row in rows for record in db.execute('SELECT * FROM ' + table + ' WHERE camera=? AND id=?', (row['camera'], row['id']))]
        return dict(rows=[dict(r) for r in rows], metadata=metadata)

    def quarantine(self, expected, plan_id, ordinal, config, offload=None):
        ns = self.ns
        # Hash outside the mutex: a multi-GB verification must not stall lists,
        # playback, capture imports, pause requests or another user's controls.
        with ns['external'](require_reserve=False) as check_root, self.db() as check_db:
            checked = self.current(check_db, expected, plan_id)
            verified = {}
            for entry in self.family(check_db, checked):
                path, signature = library_items.checked_path(ns, check_root, entry)
                if archive.sha(path) != entry['sha'] or library_items.checked_path(ns, check_root, entry)[1] != signature:
                    raise library_items.Refused('Source bytes changed; original retained')
                verified[(entry['camera'], entry['id'])] = (revision(entry), signature)
        with contextlib.ExitStack() as stack:
            if not ns['PURGE_LOCK'].acquire(blocking=False):
                raise library_items.Refused('Another cleanup has priority; original retained')
            stack.callback(ns['PURGE_LOCK'].release)
            if not ns['LIBRARY_LOCK'].acquire(timeout=1):
                raise library_items.Refused('Archive transfer is finishing; retrying later')
            stack.callback(ns['LIBRARY_LOCK'].release)
            with self.control, ns['external'](require_reserve=False) as root, self.db() as db:
                row = self.current(db, expected, plan_id)
                rows = self.family(db, row)
                paths = [(r, *library_items.checked_path(ns, root, r)) for r in rows]
                if (len(paths) != len(verified) or any(verified.get((r['camera'], r['id'])) != (revision(r), signature) for r, _, signature in paths)):
                    raise library_items.Refused('Source or metadata changed during verification; retry safely')
                snapshot = self.snapshot(db, rows); trash_id = uuid.uuid4().hex
                if offload:
                    proof, artifact_data = offload['receipt'], offload['artifact']
                    if (proof.get('sha') != artifact_data.get('sha') or proof.get('bytes') != artifact_data.get('bytes')
                            or not proof.get('verifiedEpoch') or proof.get('sourceSha') != row['sha']
                            or proof.get('originalPixels') is not True or not proof.get('path') or not proof.get('destination')
                            or artifact_data.get('snapshotHash') != policy.fingerprint(snapshot)):
                        raise library_items.Refused('Cloud archive no longer matches the exact original and metadata; local files retained')
                    snapshot['cloudOffload'] = offload
                directory = safe_dir(root, ('.lifecycle', 'trash', trash_id))
                db.execute('INSERT INTO lifecycle_trash VALUES(?,?,?,?,?,?,?,?)',
                    (trash_id, time.time(), time.time() + config['trashDays'] * 86400, 'preparing',
                     policy.canonical(snapshot), plan_id, ordinal, 'Journal committed before any source move.'))
                for r in rows:
                    db.execute('INSERT OR REPLACE INTO library_item_deletions VALUES(?,?,?,?,?,?,?,?)',
                        tuple(r[k] for k in ('camera', 'id', 'name', 'kind', 'bytes', 'mtime', 'sha')) + (time.time(),))
                db.commit()
                try:
                    cancel = ns.get('cancel_library_preparation')
                    if cancel:
                        cancel(rows)
                    with ns['PLAY_JOBS_LOCK']:
                        if any(any(k.startswith(r['id'] + '.') and v.get('state') in ('queued', 'preparing')
                                   for k, v in ns['PLAY_JOBS'].items()) for r in rows):
                            raise library_items.Refused('A legacy preview worker is finishing; original retained')
                    for r, path, signature in paths:
                        if library_items.checked_path(ns, root, r)[1] != signature:
                            raise library_items.Refused('File changed before Trash move')
                        os.replace(path, directory / (r['id'] + '.bin'))
                    for changed in {directory, *(p.parent for _, p, _ in paths)}:
                        sync_directory(changed)
                    tables = set(snapshot['metadata'])
                    for r in rows:
                        library_items.forget(db, r, tables)
                    # This durable commit is the offload point of no return. A
                    # restart completes only this already-authorized transaction,
                    # never an uncommitted upload or a legacy Trash item.
                    db.execute('UPDATE lifecycle_trash SET state=?,message=? WHERE id=?',
                        ('offloading' if offload else 'held', 'Verified cloud offload committed; reclaiming local space.' if offload else
                         'Recoverable until the displayed expiry; only this reviewed revision moved.', trash_id))
                    db.execute('UPDATE lifecycle_results SET state=?,message=?,updated=? WHERE plan=? AND ordinal=?',
                        ('offloading' if offload else 'complete', 'Cloud verified; local removal committed.' if offload else
                         'Original moved to recoverable Trash; verification receipt preserved.', time.time(), plan_id, ordinal))
                    db.commit()
                except Exception:
                    db.rollback()
                    self.restore(trash_id, recovering=True)
                    raise
        return trash_id

    def _quarantine_verified_offload(self, row, plan_id, ordinal, config, offload):
        # A recording import can own the publication mutex for its full copy.
        # Retain this freshly verified receipt while retrying only publication;
        # quarantine rechecks approval, protection and exact source bytes every
        # time. Never redo an upload/read-back just because that mutex was busy.
        deadline = time.monotonic() + 120
        while True:
            try:
                return self.quarantine(row, plan_id, ordinal, config, offload=offload)
            except library_items.Refused as error:
                if str(error) not in ('Another cleanup has priority; original retained',
                                     'Archive transfer is finishing; retrying later'):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Pending('Cloud copy verified; local cleanup is waiting for recording imports. Originals retained.') from error
                library_archive_pool.get(self.ns).phase('finalizing',
                    'Cloud copy verified; waiting for recording imports before freeing local space', name=row['name'])
                time.sleep(min(2, remaining))

    def finish_offload(self, transfer_id):
        """Idempotently finish a committed offload, not a timed Trash expiry.

        Files first enter the existing crash-recoverable move journal. Only its
        committed offloading state permits unlink. Missing bins then represent
        prior unlinks, so crash recovery cannot double-count reclaimed bytes.
        """
        if not re.fullmatch(r'[a-f0-9]{32}', str(transfer_id)):
            raise ValueError('Invalid offload identity')
        with self.db() as db:
            journal = db.execute('SELECT * FROM lifecycle_trash WHERE id=?', (transfer_id,)).fetchone()
            if not journal or journal['state'] not in ('offloading', 'offloaded'):
                raise ValueError('No committed cloud offload')
            if journal['state'] == 'offloaded':
                return
            snapshot = json.loads(journal['snapshot'])
        proof = snapshot['cloudOffload']['receipt']; artifact_data = snapshot['cloudOffload']['artifact']
        original_snapshot = {k: v for k, v in snapshot.items() if k != 'cloudOffload'}
        if (not proof.get('verifiedEpoch') or proof.get('originalPixels') is not True
                or proof.get('sha') != artifact_data.get('sha') or proof.get('bytes') != artifact_data.get('bytes')
                or not proof.get('path') or not proof.get('destination')
                or artifact_data.get('snapshotHash') != policy.fingerprint(original_snapshot)):
            raise OSError('Cloud offload journal failed verification; remaining local files retained')
        ns = self.ns
        with ns['external'](require_reserve=False) as root:
            directory = safe_dir(root, ('.lifecycle', 'trash', transfer_id))
            signatures = {}
            signature = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            for row in snapshot['rows']:
                path = directory / (row['id'] + '.bin')
                if path.is_symlink():
                    raise OSError('Unsafe offload source')
                if path.exists():
                    before = path.stat()
                    if not path.is_file() or before.st_size != row['bytes'] or archive.sha(path) != row['sha']:
                        raise OSError('Offload source changed; remaining local files retained')
                    signatures[row['id']] = signature(before)
            with ns['PURGE_LOCK'], self.control, ns['LIBRARY_LOCK'], self.db() as db:
                current = db.execute('SELECT state FROM lifecycle_trash WHERE id=?', (transfer_id,)).fetchone()
                if current[0] != 'offloading':
                    return
                freed = 0
                for row in snapshot['rows']:
                    path = directory / (row['id'] + '.bin')
                    before = signatures.get(row['id'])
                    if path.is_symlink() or (path.exists() and (before is None or signature(path.stat()) != before)):
                        raise OSError('Offload source changed before removal')
                    if path.exists():
                        path.unlink()
                    freed += row['bytes']
                    sync_directory(directory)
                    db.execute('UPDATE lifecycle_results SET freed=?,updated=? WHERE plan=? AND ordinal=?',
                        (freed, time.time(), journal['plan'], journal['ordinal']))
                    db.commit()
                # Retain the portable manifest and cloud receipt in the journal,
                # but do not retain a second full ZIP on the DVR.
                try:
                    self.artifact_path(root, artifact_data['relative'], allow_missing=True).unlink(missing_ok=True)
                    artifact_data = dict(artifact_data, relative='', cloudOnly=True)
                except OSError:
                    artifact_data = dict(artifact_data, stagingRetained=True)
                cache_retained = False
                for row in snapshot['rows']:
                    for cache_dir in (ns['THUMB_CACHE'], ns['PLAY_CACHE']):
                        if cache_dir.is_symlink():
                            continue
                        for cache in cache_dir.glob(row['id'] + '.*'):
                            if (re.fullmatch(re.escape(row['id']) + r'(?:\.[a-f0-9]{20})?(?:\.fast)?\.(?:jpg|mp4)', cache.name)
                                    and cache.is_file() and not cache.is_symlink()):
                                try:
                                    cache.unlink()
                                except OSError:
                                    cache_retained = True
                message = 'Moved to verified cloud archive; local originals removed immediately. No Trash hold. Cloud archive is the remaining copy.'
                if artifact_data.get('stagingRetained'):
                    message += ' Temporary ZIP cleanup needs attention.'
                if cache_retained:
                    message += ' Some disposable preview caches could not be removed.'
                db.execute("UPDATE lifecycle_results SET state='complete',message=?,freed=?,artifact=?,updated=? WHERE plan=? AND ordinal=?",
                    (message, freed, policy.canonical(artifact_data), time.time(), journal['plan'], journal['ordinal']))
                db.execute("UPDATE lifecycle_trash SET state='offloaded',message=? WHERE id=?", (message, transfer_id))
                db.commit()
                self.message = message
                library_archive_pool.get(self.ns).phase('complete',message,worker=artifact_data.get('worker',''))

    def restore(self, trash_id, recovering=False):
        if not re.fullmatch(r'[a-f0-9]{32}', str(trash_id)):
            raise ValueError('Invalid Trash item')
        # Verify large data outside Library/control locks, then recheck paths inside.
        with self.db() as db:
            trash = db.execute('SELECT * FROM lifecycle_trash WHERE id=?', (trash_id,)).fetchone()
            if not trash or trash['state'] not in (('preparing',) if recovering else ('held', 'restore_requested')):
                raise ValueError('This Trash item is not restorable')
            snapshot = json.loads(trash['snapshot'])
        with self.ns['external'](require_reserve=False) as root:
            directory = safe_dir(root, ('.lifecycle', 'trash', trash_id))
            for row in snapshot['rows']:
                source = directory / (row['id'] + '.bin')
                if source.is_symlink() or source.exists() and (source.stat().st_size != row['bytes'] or archive.sha(source) != row['sha']):
                    raise OSError('Trash verification failed; files retained for recovery')
            with self.control, self.ns['LIBRARY_LOCK'], self.db() as db:
                for row in snapshot['rows']:
                    rel = self.ns['_catalog_path_parts'](row)
                    target = root.joinpath(*rel.parts)
                    safe_dir(root, rel.parts[:-1])
                    source = directory / (row['id'] + '.bin')
                    old = db.execute('SELECT * FROM files WHERE camera=? AND id=?', (row['camera'], row['id'])).fetchone()
                    if old and revision(old) != revision(row) or target.exists() and source.exists():
                        raise OSError('A newer item occupies the original location; no overwrite performed')
                    if source.exists():
                        os.replace(source, target)
                        sync_directory(source.parent); sync_directory(target.parent)
                    elif not recovering or not target.is_file():
                        raise OSError('Recovery source is missing; nothing was overwritten')
                    keys = list(row)
                    db.execute('INSERT OR REPLACE INTO files(' + ','.join(keys) + ') VALUES(' + ','.join('?' for _ in keys) + ')', tuple(row.values()))
                    db.execute('DELETE FROM library_item_deletions WHERE camera=? AND id=? AND sha=?', (row['camera'], row['id'], row['sha']))
                for table, records in snapshot['metadata'].items():
                    for record in records:
                        keys = list(record)
                        db.execute('INSERT OR REPLACE INTO ' + table + '(' + ','.join(keys) + ') VALUES(' + ','.join('?' for _ in keys) + ')', tuple(record.values()))
                db.execute("UPDATE lifecycle_trash SET state='restored',message='Original media and metadata restored.' WHERE id=?", (trash_id,))
                if not recovering:
                    for row in snapshot['rows']:
                        if policy.visible(row):
                            db.execute('INSERT OR REPLACE INTO lifecycle_protection VALUES(?,?,?,?)', (row['camera'], row['id'], row['sha'], time.time()))
        return {'restored': True, 'protected': not recovering, 'message': 'Restored media is protected from future workflows.'}

    def queue_restore(self, trash_id):
        if not self.restore_slots.acquire(blocking=False):
            raise ValueError('Another restore is being verified; retry shortly')
        try:
            with self.control, self.db() as db:
                row = db.execute('SELECT state FROM lifecycle_trash WHERE id=?', (trash_id,)).fetchone()
                if not row or row['state'] != 'held':
                    raise ValueError('This item is not in recoverable Trash')
                db.execute("UPDATE lifecycle_trash SET state='restore_requested',message='Verifying original bytes before restore.' WHERE id=?", (trash_id,))
        except Exception:
            self.restore_slots.release(); raise
        def worker():
            try:
                self.restore(trash_id)
            except Exception:
                with self.db() as db:
                    db.execute("UPDATE lifecycle_trash SET state='held',message='Restore could not be verified; Trash originals retained.' WHERE id=? AND state='restore_requested'", (trash_id,))
            finally:
                self.restore_slots.release()
        threading.Thread(target=worker, daemon=True, name='library-restore').start()
        return {'state': 'restoring', 'message': 'Restore queued. Original bytes are verified in the background; refresh Trash for the result.'}

    def artifact(self, row, rule, cpu_ceiling=None):
        with contextlib.ExitStack() as cache_leases:
            with self.db() as db:
                current = self.current(db, row)
                rows = self.family(db, current); snapshot = self.snapshot(db, rows)
            with self.ns['external'](require_reserve=False) as root:
                path, signature = library_items.checked_path(self.ns, root, row)
                entries = []
                for entry in rows:
                    source, _ = library_items.checked_path(self.ns, root, entry)
                    entries.append((entry['name'], source, entry['sha']))
                if rule['format'].startswith('h264'):
                    import library_workload
                    if not library_workload.CONFIG.is_file():
                        raise OSError('Shared video workers are not configured; original retained')
                    if library_workload.POOL is None:
                        with self.ns['MEDIA_LOCKS_GUARD']:
                            if library_workload.POOL is None:
                                library_workload.POOL = library_workload.Pool(self.ns)
                    pool = library_workload.POOL
                    handler = object.__new__(self.ns['Handler'])
                    tier = 'fast' if rule['format'] == 'h264_small' else 'full'
                    _, _, archive_input, _ = pool.describe(handler, row, tier)
                    cache_leases.enter_context(library_playback_cache.get(self.ns).lease(archive_input))
                    result, code = pool.ensure(handler, row, tier, 80)
                    if code != 200 or result.get('state') != 'ready':
                        raise Pending('Waiting for the shared video worker; interactive playback has priority')
                    _, _, prepared, _ = pool.describe(handler, row, tier)
                    entries = [(Path(row['name']).stem + '.mp4', prepared, archive.sha(prepared))] + [e for e in entries if e[0] != row['name']]
                directory = safe_dir(root, ('.lifecycle', 'archives'))
                key = policy.fingerprint(dict(source=revision(row), rule=rule, metadata=snapshot))
                target = directory / (key + '.zip')
                manifest = dict(application='CCC Library archive', version=1, sourceSha=row['sha'], sourceId=row['id'],
                                format=rule['format'], lossy=rule['format'].startswith('h264'), createdEpoch=time.time(), **snapshot)
                if target.is_symlink():
                    raise OSError('Unsafe archive target')
                if target.exists():
                    with zipfile.ZipFile(target) as existing:
                        saved = json.loads(existing.read('manifest.json'))
                        if (saved['sourceSha'] != row['sha'] or saved['sourceId'] != row['id'] or saved['format'] != rule['format']
                                or saved.get('rows') != snapshot['rows'] or saved.get('metadata') != snapshot['metadata'] or existing.testzip()):
                            raise OSError('An existing archive does not match this exact source')
                        for name, _, expected_sha in entries:
                            digest = __import__('hashlib').sha256()
                            with existing.open(name) as contents:
                                for chunk in iter(lambda: contents.read(1024 * 1024), b''):
                                    digest.update(chunk)
                            if digest.hexdigest() != expected_sha:
                                raise OSError('An existing archive failed source-byte verification')
                    result = dict(sha=archive.sha(target), bytes=target.stat().st_size)
                else:
                    staging_bytes=row['bytes']*2
                    staging_reserve=int(self.ns['CFG'].get('reserveBytes',2*1024**3))
                    try:
                        cache_leases.enter_context(library_playback_cache.get(self.ns).reserve(target,staging_bytes,archive=True,reserve=staging_reserve))
                    except library_playback_cache.Busy as error:
                        import library_archive_emergency
                        emergency=library_archive_emergency.admission(self.ns,root,target,rule,entries,manifest,
                            staging_bytes,self.destinations(),archive.test_destination)
                        if emergency is None:raise Pending(str(error)) from error
                        staging_bytes=emergency['bytes'];staging_reserve=emergency['reserve']
                        cache_leases.enter_context(library_playback_cache.get(self.ns).reserve(target,staging_bytes,
                            archive=True,reserve=staging_reserve,emergency_archive=True))
                    if shutil.disk_usage(root).free < staging_bytes + staging_reserve:
                        raise Pending('Waiting for archive working space. Use Free DVR space to recover headroom.')
                    runtime=library_archive_pool.get(self.ns)
                    try:
                        result=runtime.prepare(target,entries,manifest,rule['action']!='cloud_offload',
                            cpu_ceiling if cpu_ceiling is not None else self.settings()[0]['cpuCeiling'])
                    except library_archive_pool.Deferred as error:
                        raise Pending(str(error)) from error
                    if result is None:
                        # Installations without an enrolled pool retain the local
                        # path, with the CPU guard applied only to this heavy step.
                        try:
                            import psutil
                            cpu=psutil.cpu_percent(interval=.1)
                        except ImportError:cpu=min(100,os.getloadavg()[0]/max(1,os.cpu_count())*100)
                        if cpu>(cpu_ceiling if cpu_ceiling is not None else self.settings()[0]['cpuCeiling']):
                            raise Pending('Waiting for local archive capacity; enroll a spare worker to share preparation')
                        result = archive.write_zip(target, entries, manifest, compress=rule['action'] != 'cloud_offload')
                if library_items.checked_path(self.ns, root, row)[1] != signature:
                    raise OSError('Original changed; archive cannot authorize source removal')
                return dict(result, relative=result.get('relative','.lifecycle/archives/' + target.name), snapshotHash=policy.fingerprint(snapshot))

    def record(self, plan, ordinal, item, state, message, artifact_data=None, receipt=None, freed=0):
        with self.db() as db:
            old = db.execute('SELECT artifact,receipt FROM lifecycle_results WHERE plan=? AND ordinal=?', (plan, ordinal)).fetchone()
            artifact_data = artifact_data or (json.loads(old['artifact']) if old else {})
            artifact_data = dict(artifact_data, sourceRevision=policy.fingerprint(revision(item['row'])))
            receipt = receipt or (json.loads(old['receipt']) if old else {})
            db.execute('INSERT INTO lifecycle_results VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(plan,ordinal) DO UPDATE SET '
                       'state=excluded.state,updated=excluded.updated,artifact_bytes=excluded.artifact_bytes,freed=excluded.freed,message=excluded.message,artifact=excluded.artifact,receipt=excluded.receipt,attempts=lifecycle_results.attempts+excluded.attempts',
                (plan, ordinal, item['row']['camera'], item['row']['id'], item['ruleHash'], state, time.time(),
                 item['row']['bytes'], (artifact_data or {}).get('bytes', 0), freed, message,
                 policy.canonical(artifact_data), policy.canonical(receipt), 1 if state in ('retry', 'failed') else 0))

    def execute(self, plan_id, ordinal, item, config):
        row, rule = item['row'], item['rule']; artifact_data = {}; receipt = {}
        with self.db() as db:
            self.current(db, row, plan_id)
            if rule['requireCloud']:
                verified = db.execute("SELECT receipt FROM lifecycle_results WHERE camera=? AND id=? AND state='complete'", (row['camera'], row['id'])).fetchall()
                if not any(json.loads(x[0]).get('sourceSha') == row['sha'] and json.loads(x[0]).get('verifiedEpoch') and json.loads(x[0]).get('originalPixels') for x in verified):
                    raise Pending('Waiting for a verified cloud backup of this exact original')
        if rule['action'] != 'trash':
            self.message = 'Preparing original-quality archive: ' + row['name']
            pool = library_archive_pool.get(self.ns)
            pool.phase('preparing', 'Preparing and checking the archive', name=row['name'])
            artifact_data = self.artifact(row, rule, cpu_ceiling=config['cpuCeiling'])
            self.record(plan_id, ordinal, item, 'prepared', 'Local archive verified; original retained pending final action.', artifact_data)
            if rule['action'].startswith('cloud'):
                selected = next((d for d in self.destinations() if d['id'] == rule['destination']), None)
                if not selected:
                    raise OSError('Cloud destination removed; original retained')
                with self.ns['external'](require_reserve=False) as root:
                    self.message = 'Uploading and fully verifying cloud archive: ' + row['name'] + '. Local original remains until verification finishes.'
                    def transfer_progress(stage, processed, total):
                        message = ('Reading the cloud copy back to verify its checksum' if stage == 'verifying'
                                   else 'Uploading the verified archive to cloud storage')
                        pool.phase('cloud-transfer', message, transferPhase=stage, transferredBytes=processed,
                                   totalBytes=total, worker=artifact_data.get('worker',''), name=row['name'])
                    transfer_progress('uploading', None, artifact_data.get('bytes'))
                    source = self.artifact_path(root, artifact_data['relative'])
                    target = row['camera'] + '/' + row['kind'] + '/' + datetime.fromtimestamp(row['epoch']).strftime('%Y-%m-%d') + '/' + row['id'] + '-' + artifact_data['sha'][:20] + '-' + rule['format'] + '.zip'
                    receipt = archive.cloud_copy(source, target, selected, config['uploadMiB'], progress=transfer_progress)
                    pool.phase('finalizing', 'Cloud copy verified; rechecking the DVR original', name=row['name'])
                    receipt['sourceSha'] = row['sha']
                    receipt['originalPixels'] = not rule['format'].startswith('h264')
                    self.record(plan_id, ordinal, item, 'prepared', 'Cloud copy verified; rechecking original before any source removal.', artifact_data, receipt)
                    locations = self.ns.get('library_locations')
                    if locations and locations.ready.is_set() and receipt['originalPixels']:
                        locations.archive_verified(row, source, receipt, selected)
        # A pause, protection change, deletion or replacement during upload/encoding
        # cannot authorize removal. Revalidate here and again inside quarantine.
        with self.db() as db:
            self.current(db, row, plan_id)
        if rule['action'] == 'cloud_offload':
            artifact_data = dict(artifact_data, sourceRevision=policy.fingerprint(revision(row)))
            transfer_id = self._quarantine_verified_offload(row, plan_id, ordinal, config, offload=dict(receipt=receipt, artifact=artifact_data))
            try:
                self.finish_offload(transfer_id)
            except Exception:
                # Preserve the committed journal; the next tick resumes this
                # exact transaction rather than uploading or removing anew.
                self.message = 'Cloud verified. Committed local cleanup will retry; inspect the batch report. Remaining local files are retained.'
            return
        if policy.destructive(rule):
            self.record(plan_id, ordinal, item, 'prepared', 'Verification finished; rechecking original before recoverable Trash.', artifact_data, receipt)
            self.quarantine(row, plan_id, ordinal, config)
        if rule['action'].startswith('cloud'):
            try:
                with self.ns['external'](require_reserve=False) as root:
                    self.artifact_path(root, artifact_data['relative']).unlink()
                artifact_data = dict(artifact_data, relative='', cloudOnly=True)
            except OSError:
                # A verified upload/source move is already complete. Retain and
                # report a staging copy rather than retrying a removed source.
                artifact_data = dict(artifact_data, stagingRetained=True)
        message = 'Verified; original moved to recoverable Trash.' if policy.destructive(rule) else 'Verified; original retained.'
        if artifact_data.get('stagingRetained'):
            message += ' Local staging archive retained because its cleanup could not finish.'
        self.record(plan_id, ordinal, item, 'complete', message, artifact_data, receipt)
        library_archive_pool.get(self.ns).phase('complete','Backup action completed; reviewed originals and cloud verification checked',worker=artifact_data.get('worker',''))

    def artifact_path(self, root, relative, allow_missing=False):
        import library_local_archive
        temporary=library_local_archive.resolve(self.ns,root,relative,allow_missing)
        if temporary is not None:return temporary
        if not re.fullmatch(r'\.lifecycle/archives/[a-f0-9]{64}\.zip', str(relative)):
            raise ValueError('Invalid archive identity')
        target = root
        for part in relative.split('/'):
            target = target / part
            if target.is_symlink():
                raise OSError('Unsafe archive path')
        if not target.is_file() and not (allow_missing and not target.exists()):
            raise OSError('Archive is not available')
        return target

    def expire_trash(self):
        config, enabled = self.settings()
        if not enabled:
            return
        with self.db() as db:
            items = db.execute("SELECT * FROM lifecycle_trash WHERE state IN ('held','purging') AND expires<=? ORDER BY expires LIMIT 10", (time.time(),)).fetchall()
        for item in items:
            # Only Trash belonging to this still-authorized policy can expire.
            with self.control, self.db() as db:
                plan = db.execute('SELECT * FROM lifecycle_plans WHERE id=?', (item['plan'],)).fetchone()
                if not get(db, 'enabled', False) or not plan or plan['config_hash'] != policy.fingerprint(config):
                    continue
                snapshot = json.loads(item['snapshot'])
                if any(db.execute('SELECT 1 FROM lifecycle_protection WHERE camera=? AND id=? AND sha=?', (r['camera'], r['id'], r['sha'])).fetchone() for r in snapshot['rows']):
                    continue
                day = policy.local_now(config).date().isoformat()
                used = get(db, 'budget-' + day, dict(items=0, bytes=0))
                size = sum(r['bytes'] for r in snapshot['rows'])
                if (config['dailyItems'] > 0 and used['items'] >= config['dailyItems']) or used['bytes'] + size > config['dailyGiB'] * 1024**3:
                    self.message = 'Daily budget reached; remaining Trash is retained.'
                    break
                put(db, 'budget-' + day, dict(items=used['items'] + 1, bytes=used['bytes'] + size))
                db.execute("UPDATE lifecycle_trash SET state='purging' WHERE id=?", (item['id'],)); db.commit()
                freed = 0
                with self.ns['external'](require_reserve=False) as root:
                    directory = safe_dir(root, ('.lifecycle', 'trash', item['id']))
                    for row in snapshot['rows']:
                        path = directory / (row['id'] + '.bin')
                        if path.is_symlink() or path.exists() and (not path.is_file() or path.stat().st_size != row['bytes']):
                            raise OSError('Unexpected Trash file; expiry stopped safely')
                        if path.exists():
                            path.unlink(); freed += row['bytes']
                db.execute("UPDATE lifecycle_trash SET state='expired',message='Grace period ended; these reviewed originals were permanently removed.' WHERE id=?", (item['id'],))
                db.execute('UPDATE lifecycle_results SET freed=freed+?,updated=? WHERE plan=? AND ordinal=?', (freed, time.time(), item['plan'], item['ordinal']))

    def tick(self):
        if not self.ns['CFG'].get('central') or not self.work.acquire(blocking=False):
            return
        waits = {}
        try:
            if not self.initialized:
                with self.db() as db:
                    pending = [r[0] for r in db.execute("SELECT id FROM lifecycle_trash WHERE state='preparing'")]
                    db.execute("UPDATE lifecycle_trash SET state='held',message='A restore was interrupted by a restart; originals remain in Trash. Restore again to resume.' WHERE state='restore_requested'")
                for trash_id in pending:
                    self.restore(trash_id, recovering=True)
                self.initialized = True
            with self.db() as db:
                committed = db.execute("SELECT id FROM lifecycle_trash WHERE state='offloading' ORDER BY created LIMIT 1").fetchone()
            if committed:
                self.finish_offload(committed[0])
                return True
            guard = self.ns.get('library_space_guard')
            if guard:
                guard.prepare()
            config, enabled = self.settings(); day_config = config
            today = policy.local_now(day_config).date().isoformat()
            with self.db() as db:
                last = get(db, 'lastScheduled', '')
            if enabled and today != last and policy.local_now(config).strftime('%H:%M') >= config['runTime']:
                self.plan(config, mode='scheduled')
                with self.db() as db:
                    put(db, 'lastScheduled', today)
            with self.db() as db:
                plans = db.execute("SELECT * FROM lifecycle_plans WHERE state IN ('waiting','running') AND not_before<=? ORDER BY created", (time.time(),)).fetchall()
                cloud_authorization_retry = get(db, CLOUD_AUTHORIZATION_RETRY_KEY, {})
                try:
                    emergency = get(db, 'emergency-offload', {})
                except ValueError:
                    emergency = {}
            if not plans and not enabled:
                return
            urgent_plans = set()
            if plans:
                try:
                    with self.ns['external'](require_reserve=False) as root:
                        capacity = shutil.disk_usage(root)
                except OSError:
                    pass  # The normal mount checks still guard each action.
                else:
                    if capacity.free < capacity.total * LOW_DVR_FREE_FRACTION:
                        for plan in plans:
                            rules = json.loads(plan['config'])['rules']
                            actions = {rule['action'] for rule in rules if rule['enabled']}
                            if actions == {'cloud_offload'}:
                                urgent_plans.add(plan['id'])
                        # A manually approved catch-up batch gets first access
                        # to the shared budget while DVR capacity is low.
                        # Give real videos priority over small images while the drive is tight.
                        # Recheck exact revisions in the catalog before assigning priority.
                        with self.db() as db:
                            video_plans = {row[0] for row in db.execute("""SELECT DISTINCT p.id
                                FROM lifecycle_plans p JOIN json_each(p.items) entry
                                JOIN files f ON f.camera=json_extract(entry.value,'$.row.camera')
                                    AND f.id=json_extract(entry.value,'$.row.id')
                                    AND f.sha=json_extract(entry.value,'$.row.sha')
                                    AND f.bytes=json_extract(entry.value,'$.row.bytes')
                                    AND CAST(f.mtime AS TEXT)=CAST(json_extract(entry.value,'$.row.mtime') AS TEXT)
                                    AND f.path=json_extract(entry.value,'$.row.path')
                                LEFT JOIN lifecycle_results r ON r.plan=p.id AND r.ordinal=CAST(entry.key AS INTEGER)
                                LEFT JOIN lifecycle_protection protected ON protected.camera=f.camera
                                    AND protected.id=f.id AND protected.sha=f.sha
                                WHERE p.state IN ('waiting','running') AND p.not_before<=?
                                    AND json_extract(entry.value,'$.row.kind')='videos'
                                    AND json_extract(entry.value,'$.rule.action')='cloud_offload'
                                    AND protected.id IS NULL
                                    AND (r.state IS NULL OR r.state NOT IN ('complete','skipped','failed'))""", (time.time(),))}
                        plans.sort(key=lambda plan: (plan['id'] not in video_plans,
                            plan['id'] not in urgent_plans or plan['mode'] != 'once'))
            emergency_plans = []
            if (isinstance(emergency, dict) and emergency.get('day') == today
                    and type(emergency.get('expiresEpoch')) in (int, float)
                    and time.time() < emergency['expiresEpoch'] < float('inf')
                    and type(emergency.get('maxItems')) is int and 1 <= emergency['maxItems'] <= 1100
                    and type(emergency.get('maxBytes')) is int and 1 <= emergency['maxBytes'] <= 40 * 1024**3
                    and isinstance(emergency.get('plans'), dict)):
                try:
                    with self.ns['external'](require_reserve=False) as root:
                        available = os.statvfs(root)
                except OSError:
                    pass
                else:
                    if available.f_blocks > 0 and available.f_bavail < available.f_blocks * LOW_DVR_FREE_FRACTION:
                        with self.db() as db:
                            for plan in plans:
                                approved_digest = emergency['plans'].get(plan['id'])
                                if (plan['mode'] in ('scheduled', 'once') and isinstance(approved_digest, str)
                                        and re.fullmatch(r'[0-9a-f]{64}', approved_digest)
                                        and self.allowed(db, plan['id'])
                                        and hashlib.sha256(plan['items'].encode('utf-8')).hexdigest() == approved_digest):
                                    emergency_plans.append(plan)
            try:
                import psutil
                cpu = psutil.cpu_percent(interval=.1)
            except ImportError:
                cpu = min(100, os.getloadavg()[0] / max(1, os.cpu_count()) * 100)
            # CPU-heavy preparation is admitted per worker in artifact(). A busy
            # DVR must not block a healthy remote worker or low-priority cloud I/O.
            # Retain the existing local CPU guard for Trash expiry.
            if cpu <= config['cpuCeiling']:self.expire_trash()
            # Capacity protection is authorized separately from file-rule
            # schedules. It gets first access to the one worker. Below the
            # recording minimum it prioritizes fitting older videos; normal
            # chronological order resumes after that minimum is restored.
            guard_plans = [plan for plan in plans if plan['mode'] == 'space_guard']
            emergency_plans = [plan for plan in emergency_plans if plan['mode'] != 'space_guard']
            passes = [(plan, False) for plan in guard_plans]
            passes.extend((plan, True) for plan in emergency_plans)
            passes.extend((plan, False) for plan in plans if plan['mode'] != 'space_guard')
            for plan, emergency_pass in passes:
                config = json.loads(plan['config']); items = json.loads(plan['items'])
                space_protection = bool(guard and plan['mode'] == 'space_guard' and guard.is_plan(plan['id']))
                with self.db() as db:
                    if not self.allowed(db, plan['id']):
                        continue
                    used = get(db, 'budget-' + today, dict(items=0, bytes=0))
                    results = {r['ordinal']: dict(r) for r in db.execute('SELECT * FROM lifecycle_results WHERE plan=?', (plan['id'],))}
                all_done = True
                ordered = enumerate(items)
                urgent = plan['id'] in urgent_plans
                if emergency_pass:
                    ordered = ((ordinal, item) for ordinal, item in ordered
                               if item['row']['kind'] == 'videos'
                               and item['rule']['action'] == 'cloud_offload'
                               and item['rule']['format'] in ('original', 'zip')
                               and item['rule']['destination'] == 'google-drive-backup')
                if space_protection:
                    ordered = guard.relief_order(ordered)
                if emergency_pass or urgent and not space_protection:
                    ordered = sorted(ordered, key=lambda entry: -entry[1]['row']['bytes']
                                     if entry[1]['row']['kind'] == 'videos' else 0)
                for index, item in ordered:
                    result = results.get(index)
                    if result and result['state'] in ('complete', 'skipped', 'failed'):
                        continue
                    all_done = False
                    if guard and not space_protection and guard.defer_item(plan['id'], item):
                        continue
                    destination = item['rule']['destination']
                    if cloud_authorization_retry.get(destination, 0) > time.time():
                        self.message = archive.CLOUD_AUTHORIZATION_MESSAGE
                        waits[plan['id']] = dict(reason='Cloud account needs to be reconnected.', destination=destination,
                                                 nextEligibleEpoch=cloud_authorization_retry[destination])
                        continue
                    if space_protection:
                        # Maintaining recording headroom is an ongoing opt-out
                        # safeguard. Scheduled batch caps cannot silently stall
                        # it; all attempts are still counted and rate-limited.
                        file_limit, byte_limit = 0, None
                    elif emergency_pass:
                        if time.time() >= emergency['expiresEpoch'] or policy.local_now(day_config).date().isoformat() != today:
                            break
                        file_limit, byte_limit = emergency['maxItems'], emergency['maxBytes']
                    else:
                        file_limit, byte_limit = config['dailyItems'], config['dailyGiB'] * 1024**3
                    if file_limit > 0 and used['items'] >= file_limit:
                        self.message = ('Emergency video allowance reached. Remaining originals are preserved.' if emergency_pass else
                                        'Daily action budget reached. Remaining items are preserved for a later day.')
                        break
                    if byte_limit is not None and used['bytes'] + item['row']['bytes'] > byte_limit:
                        self.message = ('Emergency data allowance cannot fit this video. Its original is preserved.' if emergency_pass else
                                        'Daily data allowance cannot fit this item. Remaining items are preserved for a later day.')
                        waits[plan['id']] = dict(reason='The remaining daily data allowance is too small for the queued files.')
                        # Keep looking for a file that fits, without changing the approved set or the limit.
                        continue
                    if result and time.time() - result['updated'] < (15 if result['state']=='waiting' else 300):
                        continue
                    # An earlier batch may have moved this revision. It takes
                    # no transfer allowance to recognize a stale or protected file.
                    try:
                        with self.db() as db:
                            self.current(db, item['row'], plan['id'])
                    except library_items.Refused as error:
                        self.record(plan['id'], index, item, 'skipped', str(error))
                        return True
                    # Reserve the budget before work, including failed transfers.
                    # A cloud outage must not generate unbounded staging archives.
                    used['items'] += 1; used['bytes'] += item['row']['bytes']
                    with self.db() as db:
                        put(db, 'budget-' + today, used)
                    try:
                        waits.pop(plan['id'], None)
                        row_name = item['row']['name']
                        limits = (file_limit, byte_limit or 0) if emergency_pass or space_protection else None
                        self.active_item = (plan['id'], row_name, limits)
                        library_archive_pool.get(self.ns).phase('checking', 'Checking the exact approved recording', name=row_name)
                        self.execute(plan['id'], index, item, config)
                    except archive.CloudAuthorizationRequired as error:
                        # An account-wide rejection cannot be repaired by trying
                        # a different file. Keep this item eligible and refund
                        # its reservation without changing approved limits.
                        used['items'] -= 1
                        used['bytes'] -= item['row']['bytes']
                        cloud_authorization_retry[destination] = time.time() + CLOUD_AUTHORIZATION_RETRY_SECONDS
                        with self.db() as db:
                            put(db, 'budget-' + today, used)
                            put(db, CLOUD_AUTHORIZATION_RETRY_KEY, cloud_authorization_retry)
                        self.record(plan['id'], index, item, 'waiting', str(error))
                        self.message = str(error)
                        waits[plan['id']] = dict(reason='Cloud account needs to be reconnected.', destination=destination,
                                                 nextEligibleEpoch=cloud_authorization_retry[destination])
                        library_archive_pool.get(self.ns).phase('authorization-required', self.message, destination=destination)
                    except Pending as error:
                        used['items'] -= 1; used['bytes'] -= item['row']['bytes']
                        with self.db() as db:
                            put(db, 'budget-' + today, used)
                        self.record(plan['id'], index, item, 'waiting', str(error))
                        self.message=str(error)
                        waits[plan['id']] = dict(reason=str(error))
                    except library_items.Refused as error:
                        if str(error) in ('Another cleanup has priority; original retained',
                                         'Archive transfer is finishing; retrying later',
                                         'A legacy preview worker is finishing; original retained'):
                            used['items']-=1;used['bytes']-=item['row']['bytes']
                            with self.db() as db:put(db,'budget-'+today,used)
                            self.record(plan['id'],index,item,'waiting',str(error));self.message=str(error)
                        else:self.record(plan['id'], index, item, 'skipped', str(error))
                    except Exception:
                        attempts = (result or {}).get('attempts', 0) + 1
                        self.record(plan['id'], index, item, 'failed' if attempts >= 3 else 'retry',
                                    'Action could not be verified. Original retained; check the destination, drive and worker status.')
                        self.message = 'This action could not be verified. The DVR original is still in place.'
                        library_archive_pool.get(self.ns).phase('retry', self.message)
                        if space_protection:
                            guard.failed(plan['id'])
                    else:
                        if destination in cloud_authorization_retry:
                            del cloud_authorization_retry[destination]
                            with self.db() as db:
                                put(db, CLOUD_AUTHORIZATION_RETRY_KEY, cloud_authorization_retry)
                        return True
                    # One bounded item per tick keeps foreground services responsive.
                    return False
                if all_done and not emergency_pass:
                    with self.db() as db:
                        db.execute("UPDATE lifecycle_plans SET state='complete',message='Batch finished. Review item-level outcomes and bytes actually freed.' WHERE id=?", (plan['id'],))
        finally:
            self.active_item = None
            self.batch_waits = waits
            self.work.release()

    def processing_status(self):
        current = library_archive_pool.get(self.ns).status()
        active = self.active_item
        if active:
            current.update(batchId=active[0], name=active[1])
            if len(active) > 2 and active[2] is not None:
                protection = bool(self.ns.get('library_space_guard') and self.ns['library_space_guard'].is_plan(active[0]))
                current.update(budgetSource='space-protection' if protection else 'emergency-video', maxItems=active[2][0], maxBytes=active[2][1])
                message = current.get('message') or 'Checking the exact approved video.'
                current['message'] = ('Automatic space protection. ' if protection else 'Emergency DVR offload. ') + message
        elif current['stage'] in ('checking', 'preparing', 'verifying', 'receiving', 'prepared', 'cloud-transfer', 'finalizing'):
            # The last worker's phase isn't proof that another file is running.
            current = {k: v for k, v in current.items() if k in ('configured','workers','policy','updated')}
            current.update(stage='idle', message=self.message)
        return current

    def status(self):
        config, enabled = self.settings()
        now = policy.local_now(config)
        now_epoch = now.timestamp()
        reset = datetime.combine(now.date() + timedelta(days=1), day_time(), tzinfo=now.tzinfo).timestamp()
        current = self.processing_status()
        with self.db() as db:
            used = get(db, 'budget-' + now.date().isoformat(), dict(items=0, bytes=0))
            plans = [dict(r) for r in db.execute('''SELECT p.id,created,not_before,state,mode,message,h.hidden AS hiddenEpoch,
                json_extract(p.config,'$.dailyItems') dailyItems,
                json_extract(p.config,'$.dailyGiB') dailyGiB FROM lifecycle_plans p
                LEFT JOIN lifecycle_hidden_plans h ON h.plan=p.id ORDER BY created DESC LIMIT 100''')]
            counts = self.manifest_counts
            for plan in plans:
                if plan['id'] not in counts:
                    plan['total'] = db.execute('SELECT json_array_length(items) FROM lifecycle_plans WHERE id=?', (plan['id'],)).fetchone()[0]
                else:
                    plan['total'] = counts[plan['id']]
                progress = db.execute('''SELECT COUNT(*) processed,COALESCE(SUM(state='complete'),0) completed,
                    COALESCE(SUM(state='skipped'),0) skipped,COALESCE(SUM(state='failed'),0) failed,
                    COALESCE(SUM(state='retry'),0) retrying,COALESCE(SUM(freed),0) freed
                    FROM lifecycle_results WHERE plan=?''', (plan['id'],)).fetchone()
                plan.update(dict(progress))
                if plan['mode'] == 'space_guard' and plan['state'] in ('waiting', 'running'):
                    plan.update(self.batch_waits.get(plan['id'], {}))
                    if plan['id'] == current.get('batchId'):
                        plan['activeNow'] = True
                    elif not plan.get('reason'):
                        plan['reason'] = 'Automatic space protection is rebuilding recording headroom.'
                elif plan['state'] == 'pending_review':
                    plan['reason'] = 'Needs your approval before any file can be processed.'
                elif plan['state'] in ('waiting', 'running'):
                    file_limit = config['dailyItems'] if plan['dailyItems'] is None else plan['dailyItems']
                    data_limit = plan['dailyGiB'] or config['dailyGiB']
                    if plan['id'] == current.get('batchId'):
                        plan['activeNow'] = True
                    elif plan['not_before'] > now_epoch:
                        plan.update(waitTitle='Advance warning', reason='Waiting for the advance warning to end.',
                                    nextEligibleEpoch=plan['not_before'])
                    elif file_limit > 0 and used['items'] >= file_limit:
                        plan.update(waitTitle='Daily file limit reached', nextEligibleEpoch=reset,
                                    reason=f'{used["items"]:,} files counted across all batches today. This batch allows {file_limit:,} per day.')
                    elif used['bytes'] >= data_limit * 1024**3:
                        gib_used = used['bytes'] / 1024**3
                        plan.update(waitTitle='Daily data limit reached', nextEligibleEpoch=reset,
                                    reason=f'{gib_used:,.1f} GiB counted across all batches today. This batch allows {data_limit:,} GiB per day.')
                    else:
                        plan.update(self.batch_waits.get(plan['id'], {}))
            self.manifest_counts = {p['id']:p['total'] for p in plans}
            trash = []; trash_bytes = 0
            for row in db.execute("SELECT * FROM lifecycle_trash WHERE state IN ('held','preparing','purging','restore_requested') ORDER BY created DESC"):
                snapshot = json.loads(row['snapshot']); media = next((r for r in snapshot['rows'] if policy.visible(r)), snapshot['rows'][-1])
                size = sum(r['bytes'] for r in snapshot['rows']); trash_bytes += size
                if len(trash) < 100:
                    trash.append(dict(id=row['id'], name=media['name'], camera=media['camera'], bytes=size, expiresEpoch=row['expires'], state=row['state'], message=row['message']))
            media_usage = [dict(r) for r in db.execute("SELECT camera,kind,COUNT(*) count,COALESCE(SUM(bytes),0) bytes FROM files WHERE "
                "(kind='photos' AND (lower(name) LIKE '%.jpg' OR lower(name) LIKE '%.jpeg')) OR "
                "(kind='videos' AND (lower(name) LIKE '%.mkv' OR lower(name) LIKE '%.mp4' OR lower(name) LIKE '%.webm' OR lower(name) LIKE '%.avi')) GROUP BY camera,kind")]
            results = db.execute("SELECT COUNT(*) n,COALESCE(SUM(freed),0) freed,COALESCE(SUM(artifact_bytes),0) archives FROM lifecycle_results WHERE state='complete'").fetchone()
            protected = db.execute('SELECT COUNT(*) FROM lifecycle_protection').fetchone()[0]
            artifacts = [dict(r) for r in db.execute("SELECT plan,ordinal,camera,id,artifact_bytes,message FROM lifecycle_results WHERE artifact_bytes>0 AND artifact LIKE '%\"relative\":\".lifecycle/archives/%' ORDER BY updated DESC LIMIT 50")]
        runtime = self.message
        if runtime.startswith('Automatic workflows are off.'):
            if any(p['state'] in ('waiting', 'running') for p in plans):
                runtime = 'Approved batches are queued. Their start times, daily limits and available processing capacity still apply.'
            elif enabled:
                runtime = 'Future scheduling is enabled. Waiting for the next daily review time or your approval of a batch.'
        active_plan = next((p for p in plans if p.get('activeNow')), None)
        budget_plan = active_plan or config
        queue_wait = None
        if not current.get('batchId'):
            queued = [p for p in plans if p['state'] in ('waiting', 'running') and
                      p['completed'] + p['skipped'] + p['failed'] < p['total']]
            due = [p for p in queued if p['not_before'] <= now_epoch]
            candidates = due or queued
            if candidates and all(p.get('reason') for p in candidates):
                waiting = min(candidates, key=lambda p: (p.get('nextEligibleEpoch') or float('inf'), p['created']))
                queue_wait = dict(title=waiting.get('waitTitle') or 'Waiting to process', reason=waiting['reason'],
                                  nextEligibleEpoch=waiting.get('nextEligibleEpoch'), destination=waiting.get('destination'))
        guard = self.ns.get('library_space_guard')
        return dict(enabled=enabled, config=config, message=runtime, plans=plans, trash=trash,
                    spaceGuard=guard.status() if guard else None,
                    limits=dict(maxWorkflows=policy.MAX_RULES, reportList=100),
                    processing=current, queueWait=queue_wait, dailyBudget=dict(usedItems=used['items'], usedBytes=used['bytes'],
                        maxItems=current.get('maxItems', budget_plan['dailyItems']),
                        maxBytes=current.get('maxBytes', budget_plan['dailyGiB'] * 1024**3), resetEpoch=reset,
                        budgetSource=current.get('budgetSource', 'daily-policy'),
                        timezone=config['timezone'], batchId=active_plan['id'] if active_plan else None,
                        batchMode=active_plan['mode'] if active_plan else None),
                    destinations=self.destinations(), cloud=archive.remotes(), protectedItems=protected,
                    summary=dict(results, trashBytes=trash_bytes), mediaUsage=media_usage, archives=artifacts, timezone=config['timezone'],
                    safety='Scheduled file rules start off; automatic space protection is a separate optional safeguard. Exact source revisions only. Uploads are copied, then fully downloaded for SHA-256 verification. Trash consumes space until expiry. Pausing stops expiry and space protection. Restored media is protected.')


class Pending(OSError):
    pass


def install(handler, ns):
    engine = Lifecycle(ns)
    ns['library_lifecycle'] = engine
    overview = library_storage_overview.Overview(engine)
    old_get, old_post, old_main = handler.do_GET, handler.do_POST, ns['main']

    def parsed(request):
        value = urllib.parse.urlsplit(request.path)
        prefix = ns['CFG'].get('publicPath', '')
        path = value.path[len(prefix):] if prefix and value.path.startswith(prefix + '/') else value.path
        return path, urllib.parse.parse_qs(value.query)

    def get_request(request):
        path, query = parsed(request)
        if not path.startswith('/lifecycle/'):
            return old_get(request)
        if not ns['CFG'].get('central'):
            return request.json({'error': 'Storage workflows are hosted by the central Library'}, 404)
        try:
            if path == '/lifecycle/overview':
                return request.json(overview.snapshot())
            if path == '/lifecycle/status':
                return request.json(engine.status())
            if path == '/lifecycle/processing':
                return request.json(engine.processing_status())
            if path == '/lifecycle/folder':
                saved = next((d for d in engine.destinations() if d['id'] == query.get('id', [''])[0]), None)
                if not saved:
                    raise ValueError('Saved cloud destination not found')
                url = archive.folder_url(saved)
                request.send_response(302); request.send_header('Location', url)
                request.send_header('Cache-Control', 'no-store'); request.send_header('Content-Length', '0'); request.end_headers()
                return
            if path in ('/lifecycle/plan', '/lifecycle/report'):
                offset = policy.integer(int(query.get('offset', ['0'])[0]), 0, 100000, 'Offset')
                limit = 100000 if path.endswith('/report') else 50
                result = engine.plan_detail(query.get('id', [''])[0], offset, limit)
                if not path.endswith('/report'):
                    return request.json(result)
                output = io.StringIO(); writer = csv.writer(output)
                columns = ('name', 'camera', 'kind', 'epoch', 'bytes', 'rule', 'action', 'format', 'destination', 'state', 'message', 'artifactBytes', 'freedBytes')
                writer.writerow(columns)
                for item in result['items']:
                    writer.writerow([("'" + str(item[k])) if str(item[k]).startswith(('=', '+', '-', '@', '\t', '\r')) else item[k] for k in columns])
                body = output.getvalue().encode('utf-8-sig')
                request.send_response(200); request.send_header('Content-Type', 'text/csv; charset=utf-8')
                request.send_header('Content-Disposition', 'attachment; filename="library-workflow-report.csv"')
                request.send_header('Content-Length', str(len(body))); request.send_header('Cache-Control', 'no-store'); request.end_headers(); request.wfile.write(body); return
            if path == '/lifecycle/archive':
                with engine.db() as db:
                    row = db.execute('SELECT artifact FROM lifecycle_results WHERE plan=? AND ordinal=?', (query.get('plan', [''])[0], int(query.get('ordinal', ['-1'])[0]))).fetchone()
                if not row:
                    raise ValueError('Archive is not available')
                with ns['external'](require_reserve=False) as root:
                    target = engine.artifact_path(root, json.loads(row[0]).get('relative', ''))
                    return request.file(target, True, content_type='application/zip', download_name='camera-library-archive.zip')
            return request.json({'error': 'Not found'}, 404)
        except (ValueError, library_items.Refused) as error:
            return request.json({'error': str(error)}, 400)
        except Exception:
            return request.json({'error': 'Storage workflows temporarily unavailable. No policy is enabled automatically.'}, 503)

    def post_request(request):
        path, _ = parsed(request)
        if path.startswith('/coral-queue/retention/'):
            return request.json({'error': 'Use Library → Storage workflows to review exact items before activating retention.'}, 409)
        if not path.startswith('/lifecycle/'):
            return old_post(request)
        if not ns['CFG'].get('central'):
            return request.json({'error': 'Storage workflows are hosted centrally'}, 404)
        if not ns['_same_site_json_request'](request.headers):
            return request.json({'error': 'Same-site JSON required'}, 403)
        try:
            length = int(request.headers.get('Content-Length', '0'))
            if not 1 <= length <= MAX_BODY or request.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                raise ValueError('Expected a bounded JSON request')
            body = json.loads(request.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError('Expected a JSON object')
            if path == '/lifecycle/preview':
                return request.json(engine.plan(body))
            if path == '/lifecycle/draft':
                config = policy.validate(body)
                engine.pause(include_space_guard=False)
                with engine.db() as db:
                    put(db, 'config', config)
                return request.json({'saved': True, 'enabled': False})
            if path in ('/lifecycle/activate', '/lifecycle/run'):
                if set(body) not in ({'planId', 'confirmed'}, {'planId', 'confirmed', 'cloudOnlyConfirmed'}):
                    raise ValueError('Invalid approval')
                return request.json(engine.approve(body['planId'], body['confirmed'], once=path.endswith('/run'), cloud_only_confirmed=body.get('cloudOnlyConfirmed', False)))
            if path == '/lifecycle/run-and-schedule':
                if (set(body) != {'planId','confirmed','cloudOnlyConfirmed','immediateConfirmed','enableFuture'}
                        or body['immediateConfirmed'] is not True or body['enableFuture'] is not True):
                    raise ValueError('Explicitly confirm starting this batch now and enabling the future schedule')
                return request.json(engine.approve(body['planId'],body['confirmed'],
                    cloud_only_confirmed=body['cloudOnlyConfirmed'],start_now=True))
            if path == '/lifecycle/pause' and not body:
                return request.json(engine.pause())
            if path == '/lifecycle/history' and set(body) == {'planId', 'hidden', 'confirmed'}:
                return request.json(engine.history_visibility(body['planId'], body['hidden'], body['confirmed']))
            if path == '/lifecycle/start-now' and set(body) == {'planId', 'confirmed', 'immediateConfirmed'}:
                return request.json(engine.start_queued_now(body['planId'], body['confirmed'], body['immediateConfirmed']))
            if path == '/lifecycle/protect' and set(body) == {'items', 'enabled'}:
                return request.json(engine.protect(body['items'], body['enabled']))
            if path == '/lifecycle/cancel' and set(body) == {'planId'}:
                with engine.control, engine.db() as db:
                    plan = db.execute('SELECT mode FROM lifecycle_plans WHERE id=?', (body['planId'],)).fetchone()
                    guard = ns.get('library_space_guard')
                    if plan and plan['mode'] == 'space_guard' and guard:
                        guard.pause(db)
                    db.execute("UPDATE lifecycle_plans SET state='cancelled',message='Cancelled by user; originals retained.' WHERE id=? AND state IN ('draft','pending_review','waiting','running')", (body['planId'],))
                return request.json({'cancelled': True})
            if path == '/lifecycle/destination' and set(body) == {'destination'}:
                value = archive.destination(body['destination'])
                with engine.control, engine.db() as db:
                    saved = get(db, 'destinations', [])
                    duplicate = next((d for d in saved if d['remote'] == value['remote'] and d['folder'] == value['folder'] and d['id'] != value['id']), None)
                    if duplicate:
                        return request.json({'saved': True, 'destination': duplicate, 'reused': True})
                    if any(x['id'] == value['id'] and x != value for x in saved) and get(db, 'enabled', False):
                        raise ValueError('Pause workflows before changing a destination')
                    saved = [x for x in saved if x['id'] != value['id']]
                    if len(saved) >= 20:
                        raise ValueError('Use up to 20 cloud destinations')
                    put(db, 'destinations', [*saved, value])
                return request.json({'saved': True, 'destination': value, 'reused': False})
            if path == '/lifecycle/destination-test' and set(body) == {'destination'}:
                return request.json(archive.test_destination(body['destination']))
            if path == '/lifecycle/restore' and set(body) == {'id', 'confirmed'} and body['confirmed'] is True:
                return request.json(engine.queue_restore(body['id']), 202)
            raise ValueError('Unsupported workflow request')
        except archive.CloudAuthorizationRequired as error:
            return request.json({'error': str(error)}, 409)
        except (ValueError, TypeError, library_items.Refused) as error:
            return request.json({'error': str(error)[:240]}, 400)
        except Exception:
            return request.json({'error': 'Action could not be completed safely. Originals were not intentionally removed; check workflow reports.'}, 503)

    def loop():
        # Linux nice applies to this background thread, not HTTP/capture threads.
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)
        except (AttributeError, OSError):
            pass
        while True:
            try:
                worked = engine.tick()
            except Exception:
                worked = False
                engine.message = 'Workflow paused on an error. Original media is retained; review storage and reports.'
            time.sleep(1 if worked else 30)

    def main():
        threading.Thread(target=loop, daemon=True, name='library-lifecycle').start()
        return old_main()

    # Supersede the older unreviewed, whole-library retention scheduler if an
    # installation contains it. Existing camera capture/Coral workers are untouched.
    if 'archive_retention_scheduler' in ns:
        ns['archive_retention_scheduler'] = lambda: None
    handler.do_GET, handler.do_POST, ns['main'] = get_request, post_request, main
