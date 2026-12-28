"""Local catalog of verified cloud copies. Listing never contacts a provider.

The capture/import catalog remains local-only. A separate, revision-keyed index
survives offload and joins it for Library browsing, not for capture or retention.
"""
import json
import re
import sqlite3
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path

import detection_quality
import analysis_sampling
import library_items
import lifecycle_policy as policy

FIELDS = ('camera', 'id', 'name', 'kind', 'bytes', 'mtime', 'epoch', 'path', 'sha')


def ensure(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS library_cloud_copies(
      seq INTEGER PRIMARY KEY AUTOINCREMENT,camera TEXT,id TEXT,name TEXT,kind TEXT,
      bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,payload TEXT,
      analysis TEXT,updated REAL,UNIQUE(camera,id,sha));
    CREATE INDEX IF NOT EXISTS library_cloud_identity ON library_cloud_copies(camera,id,sha);
    CREATE TABLE IF NOT EXISTS library_catalog_ids(seq INTEGER PRIMARY KEY AUTOINCREMENT,
      camera TEXT,id TEXT,sha TEXT,UNIQUE(camera,id,sha));
    INSERT OR IGNORE INTO library_catalog_ids(camera,id,sha) SELECT camera,id,sha FROM files ORDER BY rowid;
    INSERT OR IGNORE INTO library_catalog_ids(camera,id,sha) SELECT camera,id,sha FROM library_cloud_copies ORDER BY seq;
    CREATE TRIGGER IF NOT EXISTS library_catalog_insert AFTER INSERT ON files BEGIN
      INSERT OR IGNORE INTO library_catalog_ids(camera,id,sha) VALUES(NEW.camera,NEW.id,NEW.sha);
    END;
    CREATE TRIGGER IF NOT EXISTS library_catalog_update AFTER UPDATE OF sha ON files BEGIN
      INSERT OR IGNORE INTO library_catalog_ids(camera,id,sha) VALUES(NEW.camera,NEW.id,NEW.sha);
    END;
    CREATE VIEW IF NOT EXISTS library_catalog AS
      SELECT k.seq catalog_seq,f.*,1 dvr,CASE WHEN c.seq IS NULL THEN 0 ELSE 1 END cloud,
        c.seq cloud_seq,NULL cloud_analysis
      FROM files f JOIN library_catalog_ids k ON k.camera=f.camera AND k.id=f.id AND k.sha=f.sha
      LEFT JOIN library_cloud_copies c ON c.camera=f.camera AND c.id=f.id AND c.sha=f.sha AND c.bytes=f.bytes
      UNION ALL
      SELECT k.seq,c.camera,c.id,c.name,c.kind,c.bytes,c.mtime,c.epoch,c.path,c.sha,
        0,1,c.seq,c.analysis
      FROM library_cloud_copies c JOIN library_catalog_ids k ON k.camera=c.camera AND k.id=c.id AND k.sha=c.sha
      WHERE NOT EXISTS(SELECT 1 FROM files f WHERE f.camera=c.camera AND f.id=c.id AND f.sha=c.sha AND f.bytes=c.bytes);
    ''')


def get_row(db, camera, media_id, sha=''):
    local = db.execute('SELECT * FROM files WHERE camera=? AND id=?', (camera, media_id)).fetchone()
    if local and (not sha or local['sha'] == sha):
        return dict(local)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='library_cloud_copies'").fetchone():
        return None
    row = db.execute('SELECT * FROM library_cloud_copies WHERE camera=? AND id=?' + (' AND sha=?' if sha else '') +
                     ' ORDER BY updated DESC LIMIT 1', (camera, media_id, sha) if sha else (camera, media_id)).fetchone()
    return dict(row, _cloud=True) if row else None


def source_payload(snapshot, row, sidecars=None):
    sidecars = sidecars or {}; metadata = snapshot.get('metadata', {})
    def saved(table):
        return [r for r in metadata.get(table, []) if r.get('camera') == row['camera'] and r.get('id') == row['id']]
    def exact(record):
        return (str(record.get('source_sha', record.get('sha'))) == str(row['sha']) and
                str(record.get('source_bytes', record.get('bytes'))) == str(row['bytes']) and
                str(record.get('source_mtime', record.get('mtime'))) == str(row['mtime']))
    def payload(table):
        for record in saved(table):
            if exact(record):
                try:
                    value = json.loads(record['payload'])
                    if isinstance(value, dict):
                        return value
                except (ValueError, TypeError, KeyError):
                    pass
        return {}
    stem = Path(row['name']).stem
    meta = sidecars.get(stem+'.json') or {}
    orientation = payload('media_orientation') or meta.get('orientation') or {'available': False, 'basis': 'archived-unknown'}
    analysis = analysis_sampling.compact_video_analysis(payload('media_analysis') or sidecars.get(stem+'.analysis.json') or sidecars.get(stem+'.companion.analysis.json') or {})
    return dict(snapshot=snapshot, meta=meta, orientation=orientation, analysis=analysis,
                properties=payload('media_properties'), sources=saved('media_source_analysis'))


class Locations:
    def __init__(self, ns):
        self.ns = ns
        self.ready = threading.Event()
        self.error = ''
        self.schema_ready = False
        self.backfill_lock = threading.Lock()

    def remember(self, row, snapshot, receipt, destination, sidecars=None):
        library_items.identity(row)
        if (not receipt.get('verifiedEpoch') or receipt.get('originalPixels') is not True or
                receipt.get('sourceSha') != row['sha'] or not re.fullmatch(r'[a-f0-9]{64}', str(receipt.get('sha', ''))) or
                type(receipt.get('bytes')) is not int or receipt['bytes'] <= 0 or not receipt.get('path')):
            raise ValueError('Only fully verified exact-original cloud copies can enter the Library')
        if not library_items.visible(row):
            return
        payload = source_payload(snapshot, row, sidecars)
        payload.update(receipt=receipt, destination=destination)
        with self.ns['database']() as db:
            db.execute('INSERT OR IGNORE INTO library_catalog_ids(camera,id,sha) VALUES(?,?,?)', (row['camera'], row['id'], row['sha']))
            db.execute('''INSERT INTO library_cloud_copies(camera,id,name,kind,bytes,mtime,epoch,path,sha,payload,analysis,updated)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(camera,id,sha) DO UPDATE SET
              payload=excluded.payload,analysis=excluded.analysis,updated=excluded.updated''',
              tuple(row[k] for k in FIELDS) + (policy.canonical(payload), policy.canonical(payload['analysis']), time.time()))

    def archive_verified(self, row, path, receipt, destination):
        with zipfile.ZipFile(path) as zipped:
            info = zipped.getinfo('manifest.json')
            if info.file_size > 8*1024**2:
                raise ValueError('Archive manifest exceeds the safe metadata limit')
            manifest = json.loads(zipped.read(info))
            if manifest.get('sourceSha') != row['sha'] or manifest.get('lossy') or manifest.get('sourceId') != row['id']:
                raise ValueError('Archive metadata does not match this original')
            snapshot = {k: manifest[k] for k in ('rows', 'metadata')}
            sidecars = {}
            for entry in snapshot['rows']:
                if entry['name'].endswith('.json'):
                    member = zipped.getinfo(entry['name'])
                    if member.file_size <= 1024**2:
                        try:
                            value = json.loads(zipped.read(member))
                            if isinstance(value, dict):
                                sidecars[entry['name']] = value
                        except (ValueError, KeyError):
                            pass
        self.remember(row, snapshot, receipt, destination, sidecars)
        # Keep one small, upright poster before the large original is offloaded.
        # Failure is nonfatal: the Cloud badge explicitly offers on-demand retrieval.
        try:
            with self.ns['external'](require_reserve=False) as root:
                source, _ = library_items.checked_path(self.ns, root, row)
                self.ns['library_cloud_cache'].poster(row, source)
        except Exception:
            pass

    def backfill(self):
        """Recover earlier verified receipts locally; never scan/download a Drive."""
        if not self.backfill_lock.acquire(blocking=False):
            return
        try:
            with self.ns['database']() as db:
                if not self.schema_ready:
                    ensure(db)
                    self.schema_ready = True
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'lifecycle_results', 'lifecycle_plans', 'lifecycle_settings'} <= tables:
                    self.ready.set(); return
                marker = db.execute("SELECT payload FROM lifecycle_settings WHERE key='cloud-catalog-checkpoint'").fetchone()
                checkpoint = float(json.loads(marker[0])) if marker else 0
                results = [dict(r) for r in db.execute('SELECT * FROM lifecycle_results WHERE updated>? ORDER BY updated LIMIT 100', (checkpoint,))]
                destinations = self.ns['library_lifecycle'].destinations()
                plans = {}
                for result in results:
                    receipt = json.loads(result['receipt'] or '{}')
                    if receipt.get('verifiedEpoch') and receipt.get('originalPixels') is True:
                        if result['plan'] not in plans:
                            plan = db.execute('SELECT items FROM lifecycle_plans WHERE id=?', (result['plan'],)).fetchone()
                            plans[result['plan']] = json.loads(plan[0]) if plan else []
                        items = plans[result['plan']]
                        if result['ordinal'] < len(items):
                            row = items[result['ordinal']]['row']
                            journal = db.execute('SELECT snapshot,id FROM lifecycle_trash WHERE plan=? AND ordinal=? ORDER BY created DESC LIMIT 1',
                                                 (result['plan'], result['ordinal'])).fetchone()
                            snapshot = json.loads(journal['snapshot']) if journal else dict(rows=[row], metadata={})
                            snapshot = {k: snapshot[k] for k in ('rows', 'metadata')}
                            if not journal:
                                snapshot = self.ns['library_lifecycle'].snapshot(db, [row])
                            destination = next((d for d in destinations if d['id'] == receipt.get('destination')), None)
                            # Release this read transaction before the catalog write.
                            db.commit()
                            if destination:
                                self.remember(row, snapshot, receipt, destination)
                    checkpoint = max(checkpoint, result['updated'])
                db.execute('INSERT OR REPLACE INTO lifecycle_settings VALUES(?,?)', ('cloud-catalog-checkpoint', json.dumps(checkpoint)))
            self.ready.set(); self.error = ''
        except Exception:
            self.error = 'Cloud catalog recovery is retrying; local recordings remain available.'
        finally:
            self.backfill_lock.release()

    def cloud(self, db, row):
        record = db.execute('SELECT * FROM library_cloud_copies WHERE camera=? AND id=? AND sha=?', (row['camera'], row['id'], row['sha'])).fetchone()
        return dict(record) if record else None

    def decorate(self, db, row, old_decorate, **kwargs):
        row = dict(row); record = self.cloud(db, row)
        local = db.execute('SELECT 1 FROM files WHERE camera=? AND id=? AND sha=? AND bytes=?',
                           tuple(row[k] for k in ('camera','id','sha','bytes'))).fetchone() is not None
        clean = {k: row[k] for k in FIELDS}
        if local or not record:
            item = old_decorate(db, clean, **kwargs)
        else:
            payload = json.loads(record['payload']); meta = payload.get('meta', {})
            orientation = self.orientation(record)
            analysis = analysis_sampling.compact_video_analysis(detection_quality.filtered(payload.get('analysis', {}), kwargs.get('minimum_confidence', .45)))
            boxes, frames = self.ns['public_analysis_boxes'](clean, analysis, max_frames=64, orientation=orientation)
            detections = self.ns['analysis_detections'](analysis); quality = analysis.get('quality') or {}
            item = self.ns['basic_item'](clean)
            item.update(cameraLabel=meta.get('cameraLabel') or row['camera'], trigger=meta.get('trigger') or item['trigger'],
                orientation=orientation, labels=quality.get('labels', []), analyzed=bool(analysis) and analysis.get('complete', True),
                detections=boxes, frames=frames, detectionCount=len(detections), analysisFrames=analysis.get('sampling',{}).get('sampledFrames',len(analysis.get('frames') or [])),
                analysisSources={'coral':dict(name='Coral',complete=analysis.get('complete', True),detections=boxes,frames=frames,sampling=analysis.get('sampling',{}))} if analysis else {},
                analysisQuality=dict(rejected=quality.get('rejected',0),reasons=quality.get('reasons',[]),minimumConfidence=kwargs.get('minimum_confidence',.45),
                    confidenceMax=quality.get('confidence',0),model=analysis.get('model',''),version=analysis.get('analysisVersion',1),sampling=analysis.get('sampling',{})))
            for source in payload.get('sources', []):
                try:
                    provider = source.get('provider') or source.get('source')
                    if provider == 'pixy':
                        data = analysis_sampling.compact_video_analysis(json.loads(source['payload'])); b, f = self.ns.get('public_source_boxes', self.ns['public_analysis_boxes'])(clean, data, orientation=orientation)
                        item['analysisSources']['pixy'] = dict(name='Pixy',complete=True,detections=b,frames=f,sampling=data.get('sampling',{}))
                except (ValueError, KeyError, TypeError):
                    pass
        info = json.loads(record['payload']) if record else {}
        item['storage'] = dict(dvr=local, cloud=bool(record), location='both' if local and record else 'dvr' if local else 'cloud',
                              provider=info.get('destination',{}).get('name','Cloud archive'), verifiedEpoch=info.get('receipt',{}).get('verifiedEpoch'),
                              cloudOnly=not local and bool(record), note='Last verified cloud copy; account connectivity is checked on retrieval.' if record else '')
        return item

    def orientation(self, record):
        value = json.loads(record['payload']).get('orientation') or {}
        if value.get('available') is False:
            return value
        try:
            return dict(self.ns['media_orientation'].normalize(value), available=True, basis=value.get('basis','archived-snapshot'))
        except (ValueError, TypeError):
            return dict(available=False, basis='archived-unknown')


def install(handler, ns):
    locations = Locations(ns); ns['library_locations'] = locations
    import library_cloud_cache
    cache = library_cloud_cache.Cache(ns, locations); ns['library_cloud_cache'] = cache
    old_decorate, old_inventory, old_main = ns['decorate_item'], ns['library_inventory'], ns['main']
    old_get, old_post = handler.do_GET, handler.do_POST
    def decorate(db, row, root=None, include_legacy=True, minimum_confidence=.45):
        if not ns['CFG'].get('central') or not locations.ready.is_set():
            return old_decorate(db,row,root,include_legacy,minimum_confidence)
        return locations.decorate(db,row,old_decorate,root=root,include_legacy=include_legacy,minimum_confidence=minimum_confidence)
    ns['decorate_item'] = decorate
    ns['library_catalog_row'] = get_row
    def inventory():
        result = old_inventory()
        if locations.ready.is_set():
            with ns['database']() as db:
                for row in db.execute('SELECT camera,COUNT(*) n,SUM(bytes) bytes FROM library_catalog WHERE dvr=0 GROUP BY camera'):
                    camera = next((c for c in result['cameras'] if c['id']==row['camera']), None)
                    if not camera:
                        camera = dict(id=row['camera'],label=row['camera'],files=0,bytes=0,photos=0,videos=0)
                        result['cameras'].append(camera)
                    camera['cloudOnlyFiles'] = row['n']
                result['locations'] = {r['location']:r['n'] for r in db.execute("SELECT CASE WHEN dvr=1 AND cloud=1 THEN 'both' WHEN dvr=1 THEN 'dvr' ELSE 'cloud' END location,COUNT(*) n FROM library_catalog GROUP BY location")}
        result['cloudCatalog'] = dict(ready=locations.ready.is_set(),message=locations.error)
        return result
    ns['library_inventory'] = inventory
    cache.install_handler(handler, old_get, old_post)
    def main():
        if ns['CFG'].get('central') or ns['CONFIG'].is_file():
            # CFG is loaded by the original main; the thread waits for that.
            def loop():
                while not ns['CFG']:
                    time.sleep(.1)
                if not ns['CFG'].get('central'):
                    return
                while True:
                    locations.backfill()
                    cache.housekeeping()
                    time.sleep(10)
            threading.Thread(target=loop,daemon=True,name='cloud-library-index').start()
        return old_main()
    ns['main'] = main
