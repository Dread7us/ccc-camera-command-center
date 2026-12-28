"""Durable, bounded requests for the existing Coral worker. Never writes media."""
import json
import re
import sqlite3
import time
import uuid

MAX_ACTIVE = 8
LEASE_SECONDS = 240


class QueueFull(ValueError):
    pass


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS coral_requests(
        job TEXT PRIMARY KEY, camera TEXT, id TEXT, source_sha TEXT,
        source_bytes INTEGER, source_mtime INTEGER, state TEXT,
        created REAL, updated REAL, progress INTEGER DEFAULT 0,
        total INTEGER DEFAULT 0, message TEXT DEFAULT '', result TEXT DEFAULT '{}')""")
    db.execute("CREATE INDEX IF NOT EXISTS coral_requests_item ON coral_requests(camera,id,created)")
    if 'priority_at' not in {row[1] for row in db.execute('PRAGMA table_info(coral_requests)')}:
        try:
            db.execute('ALTER TABLE coral_requests ADD COLUMN priority_at REAL')
        except sqlite3.OperationalError:
            if 'priority_at' not in {row[1] for row in db.execute('PRAGMA table_info(coral_requests)')}:
                raise


def identity(camera, media_id):
    if (not isinstance(camera, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', camera)
            or not isinstance(media_id, str) or not re.fullmatch(r'[a-f0-9]{64}', media_id)):
        raise ValueError('Invalid media identity')


def signature(row):
    return row['source_sha'], row['source_bytes'], row['source_mtime']


def source_signature(row):
    return row['sha'], row['bytes'], row['mtime']


def public(row):
    if row is None:
        return {'state': 'idle'}
    return {key: row[key] for key in ('job', 'camera', 'id', 'state', 'created', 'updated',
                                     'progress', 'total', 'message')} | {'result': json.loads(row['result'])}


def request(db, camera, media_id):
    identity(camera, media_id)
    ensure(db)
    db.commit()
    db.execute('BEGIN IMMEDIATE')
    row = db.execute('SELECT * FROM files WHERE camera=? AND id=?', (camera, media_id)).fetchone()
    if (row is None or not ((row['kind'] == 'photos' and row['name'].lower().endswith(('.jpg', '.jpeg')))
                           or (row['kind'] == 'videos' and row['name'].lower().endswith(('.mp4', '.mkv', '.webm', '.avi'))))):
        db.rollback()
        raise ValueError('Selected photo or video is no longer available')
    existing = db.execute("SELECT * FROM coral_requests WHERE camera=? AND id=? AND source_sha=? AND source_bytes=? AND source_mtime=? AND state IN ('queued','running') ORDER BY created DESC LIMIT 1",
                          (camera, media_id, *source_signature(row))).fetchone()
    if existing:
        if existing['state'] == 'queued':
            db.execute("UPDATE coral_requests SET priority_at=?,message='Next requested Coral analysis' WHERE job=?",
                       (time.time(), existing['job']))
        db.commit()
        return status(db, camera, media_id)
    if db.execute("SELECT COUNT(*) FROM coral_requests WHERE state IN ('queued','running')").fetchone()[0] >= MAX_ACTIVE:
        db.rollback()
        raise QueueFull('Coral request queue is full. Please retry when an analysis finishes.')
    job, now = uuid.uuid4().hex, time.time()
    db.execute("INSERT INTO coral_requests(job,camera,id,source_sha,source_bytes,source_mtime,state,created,updated,message,priority_at) VALUES(?,?,?,?,?,?,'queued',?,?,?,?)",
               (job, camera, media_id, *source_signature(row), now, now, 'Next requested Coral analysis', now))
    # Retain recent outcomes for reopening a preview; only queue history is pruned.
    db.execute("DELETE FROM coral_requests WHERE state IN ('complete','error') AND job NOT IN (SELECT job FROM coral_requests ORDER BY created DESC LIMIT 100)")
    db.commit()
    return status(db, camera, media_id)


def status(db, camera, media_id):
    identity(camera, media_id)
    ensure(db)
    row = db.execute("SELECT r.* FROM coral_requests r JOIN files f ON f.camera=r.camera AND f.id=r.id AND f.sha=r.source_sha AND f.bytes=r.source_bytes AND f.mtime=r.source_mtime WHERE r.camera=? AND r.id=? ORDER BY r.created DESC LIMIT 1",
                     (camera, media_id)).fetchone()
    value = public(row)
    if value['state'] == 'queued':
        jobs = [entry[0] for entry in db.execute("SELECT job FROM coral_requests WHERE state='queued' ORDER BY COALESCE(priority_at,created) DESC,created DESC,job")]
        if row['job'] in jobs:
            value['queuePosition'] = jobs.index(row['job']) + 1
    return value


def pending(catalog):
    try:
        with sqlite3.connect(str(catalog), timeout=2) as db:
            return bool(db.execute("SELECT 1 FROM coral_requests WHERE state IN ('queued','running') LIMIT 1").fetchone())
    except sqlite3.Error:
        return False


def claim(db):
    ensure(db)
    db.commit()
    db.execute('BEGIN IMMEDIATE')
    now = time.time()
    db.execute("UPDATE coral_requests SET state='queued',message='Resuming after worker restart' WHERE state='running' AND updated<?", (now - LEASE_SECONDS,))
    # A fresh click goes ahead of queued work; progress/lease updates must not
    # promote an older video that is still waiting for prepared pixels.
    row = db.execute("SELECT * FROM coral_requests WHERE state='queued' ORDER BY COALESCE(priority_at,created) DESC,created DESC,job LIMIT 1").fetchone()
    if row:
        db.execute("UPDATE coral_requests SET state='running',updated=?,message='Analyzing with Coral' WHERE job=?", (now, row['job']))
    db.commit()
    return row


def update(db, job, *, state='running', progress=0, total=0, message='', result=None):
    db.execute("UPDATE coral_requests SET state=?,updated=?,progress=?,total=?,message=?,result=? WHERE job=?",
               (state, time.time(), progress, total, message[:200], json.dumps(result or {}), job))
    db.commit()
