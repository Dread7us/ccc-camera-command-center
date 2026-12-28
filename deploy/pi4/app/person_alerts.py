"""Source-bound Library links for confirmed alerts. No media bytes in the index."""
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import time

LOG = logging.getLogger(__name__)
ID = re.compile('[a-f0-9]{24}')


def prepare(db):
    db.execute('''CREATE TABLE IF NOT EXISTS person_events (
        event TEXT PRIMARY KEY, camera TEXT, epoch REAL, zone TEXT, confidence REAL,
        moments TEXT, photo TEXT, category TEXT, duration REAL)''')
    db.execute('CREATE INDEX IF NOT EXISTS person_times ON person_events(camera,epoch)')
    db.execute('''CREATE TABLE IF NOT EXISTS person_media (
        event TEXT, camera TEXT, id TEXT, sha TEXT, seconds REAL,
        PRIMARY KEY(camera,id,sha,event))''')
    db.execute('CREATE INDEX IF NOT EXISTS person_event_lookup ON person_media(event)')
    db.execute('CREATE INDEX IF NOT EXISTS person_file_times ON files(camera,epoch)')
    db.execute('CREATE INDEX IF NOT EXISTS person_file_lookup ON files(camera,name)')


def store(db, event):
    if not ID.fullmatch(str(event.get('id',''))) or event.get('kind') not in ('person','zone'):
        return False
    t = event['epoch']
    times = [x for x in event.get('confirmedEpochs', [])[-5:] if type(x) in (int,float) and t-12 <= x <= t]
    db.execute('INSERT OR IGNORE INTO person_events VALUES(?,?,?,?,?,?,?,?,?)',
               (event['id'],event['camera'],t,event['zoneName'],event.get('confidence'),
                json.dumps(times or [t]),event.get('photoSha',''),event['kind'],event.get('duration',0)))
    return True


def link(db, event, row, seconds=None):
    db.execute('INSERT OR IGNORE INTO person_media VALUES(?,?,?,?,?)',
               (event, row['camera'], row['id'], row['sha'], seconds))


def zone_trigger(ns, camera, result, stamp, source, policy):
    """Describe the one existing motion trigger. Never start another recorder."""
    if not ns.get('CFG',{}).get('central') or not (policy.get('motionStills') or policy.get('motionVideo')):
        return
    try:
        zone_names = [z['name'] for z in result['zones'] if z['id'] in result['triggeredZones']]
        if not zone_names:
            return
        event=dict(id=hashlib.sha256(('zone:'+camera+str(stamp)).encode()).hexdigest()[:24],
                   epoch=stamp,camera=camera,kind='zone',zoneName=', '.join(zone_names),
                   duration=policy['motionVideoSeconds'] if policy.get('motionVideo') else 0,
                   photoSha=hashlib.sha256(source).hexdigest() if policy.get('motionStills') else '')
        # One insert; skip a busy index rather than delaying the next camera sample.
        with sqlite3.connect(ns['BASE']/'catalog.sqlite',timeout=.15) as db:
            store(db,event)
    except Exception:
        LOG.exception('Could not index zone motion')


def match_video(db, ns, root, video):
    # File time is normally the end of the recording. It is never proof of overlap.
    camera = video['camera']
    candidates = db.execute('SELECT * FROM person_events WHERE camera=? AND epoch BETWEEN ? AND ?',
                            (camera, video['epoch']-120, video['epoch']+30)).fetchall()
    if not candidates:
        return
    side = db.execute("SELECT * FROM files WHERE camera=? AND name=? AND kind='videos' LIMIT 2",
                      (camera, Path(video['name']).stem+'.json')).fetchall()
    if len(side) != 1 or not 0 < side[0]['bytes'] <= 65536:
        return
    path = ns['indexed_path'](side[0], root)
    if not path or not path.is_file():
        return
    with path.open('rb') as f:
        body = f.read(65537)
    if hashlib.sha256(body).hexdigest() != side[0]['sha']:
        return
    metadata = json.loads(body)
    if metadata.get('cameraId') != camera:
        return
    rec = metadata.get('recording', {})
    start, end = rec.get('captureStartedEpoch'), rec.get('captureEndedEpoch')
    if not all(type(v) in (int,float) and math.isfinite(v) for v in (start,end)) or not 0 < end-start <= 3600:
        return
    for event in candidates:
        matched = [t for t in json.loads(event['moments']) if start <= t <= end]
        if event['category']=='zone':
            if not event['duration']:
                continue
            # A zone can initiate or extend a segment after the triggering still.
            post = rec.get('postTriggerStartedEpoch',start)
            if type(post) in (float,int) and event['epoch'] <= post < event['epoch']+event['duration']:
                matched.append(post)
        if matched:
            link(db, event['event'], video, round(max(matched)-start, 3))


def on_import(db, ns, root, camera, name, kind, epoch, media_id, sha):
    """Runs after verified imports, whichever of the video and timing file lands last."""
    if not ns['CFG'].get('central') or (not name.startswith('motion-') and not name.endswith('.jpg')):
        return
    try:
        row = dict(camera=camera,name=name,kind=kind,epoch=epoch,id=media_id,sha=sha)
        if kind == 'photos' and name.endswith('.jpg'):
            for e in db.execute('SELECT event FROM person_events WHERE camera=? AND epoch BETWEEN ? AND ? AND photo=?',
                                (camera,epoch-30,epoch+2,sha)):
                link(db, e[0], row)
        elif kind == 'videos' and name.startswith('motion-'):
            if name.endswith('.json'):
                row = db.execute("SELECT * FROM files WHERE camera=? AND name=? AND kind='videos'",
                                 (camera,name[:-5]+'.mkv')).fetchone()
            elif not name.endswith(('.mkv','.mp4')):
                return
            if row:
                match_video(db, ns, root, row)
        if db.in_transaction:
            db.commit()
    except Exception:
        LOG.exception('Could not index alert on import')


def register(ns, events, startup=False):
    if not ns.get('CFG',{}).get('central') or 'database' not in ns:
        return
    try:
        with ns['database']() as db:
            prepare(db)
            valid = [e for e in events if store(db,e)]
            db.commit()
            if not valid:
                return
            # Recover earlier alerts and imports completed before confirmation.
            # One bounded time lookup per event, no video decoding.
            with ns['external'](require_reserve=False) as root:
                for e in valid:
                    t=e['epoch']
                    rows=db.execute("""SELECT * FROM files WHERE camera=? AND epoch BETWEEN ? AND ?
                        AND ((kind='videos' AND (name LIKE 'motion-%.mkv' OR name LIKE 'motion-%.mp4')) OR (kind='photos' AND sha=? AND name LIKE '%.jpg'))""",
                        (e['camera'], t-15, t+(120 if startup else 30),e.get('photoSha',''))).fetchall()
                    for row in rows:
                        if row['kind']=='photos':
                            if abs(row['epoch']-t)<30:
                                link(db,e['id'],row)
                        else:
                            match_video(db,ns,root,row)
    except Exception:
        LOG.exception('Could not reconcile alert media')


def summary(row):
    return dict(id=row['event'],category=row['category'],zone=row['zone'],epoch=row['epoch'],confidence=row['confidence'],camera=row['camera'])


def decorate(db, items, result, query):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='person_events'").fetchone():
        return
    event = query.get('alert',[''])[0]
    for item in items:
        rows = db.execute('''SELECT e.*,m.seconds FROM person_media m JOIN person_events e ON e.event=m.event
            WHERE m.camera=? AND m.id=? AND m.sha=? ORDER BY e.epoch DESC''',
            (item['camera'],item['id'],item['sha'])).fetchall()
        if rows:
            item['personAlerts']=[dict(summary(r),seconds=r['seconds']) for r in rows if r['category']=='person']
            item['motionZones']=list(dict.fromkeys(r['zone'] for r in rows if r['category']=='zone'))
    if ID.fullmatch(event):
        e = db.execute("SELECT * FROM person_events WHERE category='person' AND event=?",(event,)).fetchone()
        if not e:
            return
        data = result['personAlert'] = summary(e)
        data['pending'] = 0 <= time.time()-e['epoch'] < 180
        data['hasVideo'] = bool(db.execute('SELECT 1 FROM person_media WHERE event=? AND seconds IS NOT NULL',(event,)).fetchone())
        if not data['pending'] and not data['hasVideo']:
            # Offer nearby footage separately, never silently assign it to this alert.
            near = db.execute("""SELECT name FROM files WHERE camera=? AND kind='videos' AND name LIKE 'motion-%.mkv'
                               AND epoch BETWEEN ? AND ? ORDER BY epoch DESC LIMIT 1""",
                              (e['camera'],e['epoch']-3,e['epoch'])).fetchone()
            if near:
                data['nearby']=near[0]
