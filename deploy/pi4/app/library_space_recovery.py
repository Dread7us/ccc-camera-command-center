"""Reviewed bulk local cleanup and verified cloud offload for recording-space recovery."""
import contextlib
import csv
import io
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid

import library_items
import lifecycle_policy as policy

MAX_ITEMS = 50000
TABLE = '''CREATE TABLE IF NOT EXISTS library_space_plans(
    id TEXT PRIMARY KEY,created REAL,expires REAL,action TEXT,selection TEXT,
    lifecycle_id TEXT,state TEXT,progress INTEGER,freed INTEGER,message TEXT,error TEXT,
    skipped INTEGER NOT NULL DEFAULT 0,pending_bytes INTEGER NOT NULL DEFAULT 0)'''


class Recovery:
    def __init__(self, ns):
        self.ns = ns
        self.lifecycle = ns['library_lifecycle']
        self.control = threading.RLock()

    @contextlib.contextmanager
    def db(self):
        with self.ns['database']() as db:
            db.execute(TABLE)
            yield db

    def capacity(self):
        with self.ns['external'](require_reserve=False) as root:
            value = __import__('os').statvfs(root)
            return value.f_bavail * value.f_frsize, value.f_blocks * value.f_frsize

    def selection(self, request):
        if not isinstance(request, dict) or set(request) != {'action', 'camera', 'kind', 'beforeEpoch', 'targetGiB', 'destination'}:
            raise ValueError('Choose an action, device, media type and space target')
        action, camera, kind = request['action'], request['camera'], request['kind']
        if action not in ('delete_local', 'cloud_offload'):
            raise ValueError('Choose Delete local files or Move to cloud')
        if camera != '*' and (not isinstance(camera, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', camera)):
            raise ValueError('Choose a Library device')
        if kind not in ('both', 'photos', 'videos'):
            raise ValueError('Choose photos, videos, or both')
        before = request['beforeEpoch']
        if before is not None and (type(before) not in (int, float) or not math.isfinite(before) or before <= 0 or before > time.time() + 86400):
            raise ValueError('Choose a valid capture cutoff date')
        target = request['targetGiB']
        if target is not None and (type(target) not in (int, float) or not math.isfinite(target) or not .1 <= target <= 16384):
            raise ValueError('Choose a free-space target between 0.1 and 16,384 GiB')
        saved = next((value for value in self.lifecycle.destinations() if value['id'] == request['destination']), None)
        if action == 'cloud_offload' and not saved:
            raise ValueError('Choose a connected cloud destination')
        if action == 'delete_local' and request['destination']:
            raise ValueError('Local deletion does not select a cloud destination')
        free, total = self.capacity()
        needed = max(0, math.ceil(target * 1024**3) - free) if target is not None else None
        kinds = ('photos', 'videos') if kind == 'both' else (kind,)
        selected, size, skipped = [], 0, 0
        with self.lifecycle.db() as db, self.ns['external'](require_reserve=False) as root:
            rows = db.execute('SELECT * FROM files ORDER BY epoch,camera,id').fetchall()
            protected = {(row['camera'], row['id'], row['sha']) for row in db.execute('SELECT * FROM lifecycle_protection')}
            for raw in rows:
                row = dict(raw)
                if (not policy.visible(row) or row['kind'] not in kinds or camera != '*' and row['camera'] != camera
                        or before is not None and row['epoch'] >= before):
                    continue
                if needed is not None and size >= needed:
                    break
                if (row['camera'], row['id'], row['sha']) in protected:
                    skipped += 1
                    continue
                if not 0 < row['bytes'] <= 8 * 1024**3:
                    skipped += 1
                    continue
                try:
                    library_items.checked_path(self.ns, root, row)
                except (OSError, library_items.Refused):
                    skipped += 1
                    continue
                selected.append(row)
                size += row['bytes']
                if len(selected) == MAX_ITEMS:
                    break
        return selected, size, skipped, free, total

    def preview(self, request):
        with self.control, self.lifecycle.control:
            rows, size, skipped, free, total = self.selection(request)
            now = time.time()
            plan_id = uuid.uuid4().hex
            action = request['action']
            if action == 'cloud_offload' and rows:
                config = self.lifecycle.settings()[0]
                rule = dict(id='emergency-' + plan_id[:20], name='Emergency space recovery', enabled=True,
                            cameras=['*'] if request['camera'] == '*' else [request['camera']],
                            kinds=['photos', 'videos'] if request['kind'] == 'both' else [request['kind']],
                            ageDays=1, fromDate='', toDate='', capture='all', keepNewest=0,
                            action='cloud_offload', format='zip', destination=request['destination'],
                            removeOriginal=False, requireCloud=False)
                config = policy.validate(dict(config, rules=[rule]))
                items = [dict(row=row, rule=rule, ruleHash=policy.fingerprint(rule)) for row in rows]
                with self.lifecycle.db() as db:
                    db.execute('INSERT INTO lifecycle_plans VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                               (plan_id, now, now, now + 1800, policy.canonical(config), policy.fingerprint(config),
                                'draft', 'review', policy.canonical(items), 'Emergency preview. Review the selected local recordings.', ''))
            message = 'Review the exact local files before continuing.'
            if not rows:
                message = 'No matching local files need removal for this target.'
            with self.db() as db:
                db.execute('INSERT INTO library_space_plans(id,created,expires,action,selection,lifecycle_id,state,progress,freed,message,error) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (plan_id, now, now + 1800, action, policy.canonical(rows),
                            plan_id if action == 'cloud_offload' and rows else '', 'draft', 0, 0, message, ''))
            return dict(planId=plan_id, count=len(rows), bytes=size, freeBytes=free, totalBytes=total,
                        expiresEpoch=now + 1800, items=[{key:row[key] for key in ('name','camera','epoch','bytes')} for row in rows[:50]],
                        skipped=f'{skipped:,} protected, unavailable or unsupported files skipped.' if skipped else '',
                        message=message, projectedFreeBytes=min(total, free + size), manifestUrl='/storage/library/space-manifest?plan=' + plan_id,
                        dailyGiB=self.lifecycle.settings()[0]['dailyGiB'])

    def start(self, body):
        if (not isinstance(body, dict) or set(body) != {'planId','confirmed','confirmation','cloudOnlyConfirmed'}
                or body['confirmed'] is not True or type(body['cloudOnlyConfirmed']) is not bool):
            raise ValueError('Review the preview and confirm the chosen action')
        self.plan_id(body['planId'])
        with self.control:
            with self.db() as db:
                plan = db.execute('SELECT * FROM library_space_plans WHERE id=?', (body['planId'],)).fetchone()
            if not plan:
                raise ValueError('This cleanup preview was not found')
            if plan['state'] != 'draft':
                return dict(jobId=plan['id'], message=plan['message'])
            if plan['expires'] < time.time():
                raise ValueError('The preview expired. Review a fresh selection')
            rows = json.loads(plan['selection'])
            if not rows:
                raise ValueError('There are no local files to process')
            if plan['action'] == 'delete_local':
                if body['confirmation'] != 'DELETE LOCAL':
                    raise ValueError('Type DELETE LOCAL to permanently delete the reviewed local files')
                message = 'Local deletion queued. Cloud copies are preserved.'
                state = 'queued'
            else:
                if body['cloudOnlyConfirmed'] is not True:
                    raise ValueError('Confirm replacing reviewed local originals with verified cloud archives')
                with self.lifecycle.db() as db:
                    native = db.execute('SELECT mode,state,items,config FROM lifecycle_plans WHERE id=?', (plan['lifecycle_id'],)).fetchone()
                if not native or [item['row'] for item in json.loads(native['items'])] != rows:
                    raise ValueError('The cloud selection changed. Review a fresh preview')
                if native['state'] in ('cancelled','failed'):
                    raise ValueError('This cloud batch was stopped. Review a fresh preview')
                if native['mode'] == 'once' and native['state'] not in ('waiting','running','complete'):
                    raise ValueError('This cloud batch cannot resume. Review a fresh preview')
                if native['mode'] != 'once':
                    self.lifecycle.approve(plan['lifecycle_id'], True, once=True, cloud_only_confirmed=True)
                state = 'cloud'
                message = 'Cloud offload queued. Local removal follows complete cloud verification.'
            with self.db() as db:
                db.execute('UPDATE library_space_plans SET state=?,message=? WHERE id=? AND state=?',
                           (state, message, plan['id'], 'draft'))
            return dict(jobId=plan['id'], message=message)

    def status(self, plan_id):
        self.plan_id(plan_id)
        with self.db() as db:
            plan = db.execute('SELECT * FROM library_space_plans WHERE id=?', (plan_id,)).fetchone()
        if not plan:
            raise ValueError('Cleanup job was not found')
        total = len(json.loads(plan['selection']))
        result = dict(jobId=plan['id'], state=plan['state'], total=total, progress=plan['progress'],
                      completed=plan['progress'], freedBytes=plan['freed'], skipped=plan['skipped'], message=plan['message'], error=plan['error'])
        if plan['lifecycle_id'] and plan['state'] == 'cloud':
            lifecycle = self.lifecycle.status()
            native = next((row for row in lifecycle['plans'] if row['id'] == plan['lifecycle_id']), None)
            if native is None:
                with self.lifecycle.db() as db:
                    raw = db.execute('SELECT state FROM lifecycle_plans WHERE id=?',(plan['lifecycle_id'],)).fetchone()
                    counts = db.execute("""SELECT coalesce(sum(state='complete'),0) completed,
                        coalesce(sum(state='skipped'),0) skipped,coalesce(sum(state='failed'),0) failed,
                        coalesce(sum(freed),0) freed FROM lifecycle_results WHERE plan=?""",(plan['lifecycle_id'],)).fetchone()
                    if raw:
                        native = dict(raw,**dict(counts))
            if native:
                result.update(completed=native['completed'], progress=native['completed']+native['skipped']+native['failed'],
                              freedBytes=native['freed'], state='complete' if native['state'] == 'complete' else native['state'],
                              message=native.get('reason') or lifecycle['processing'].get('message') or lifecycle['message'])
                if native['failed']:
                    result['message'] += f' {native["failed"]:,} files need review in the batch report.'
                result['reportUrl'] = '/library-workflows#reports'
                if lifecycle['processing'].get('stage') == 'authorization-required':
                    result['reconnectUrl'] = '/library-workflows?reconnect=google-drive-backup#cloud'
        result['freeBytes'], result['totalBytes'] = self.capacity()
        return result

    def cancel_review(self, body):
        if not isinstance(body,dict) or set(body) != {'planId'}:
            raise ValueError('Choose a cleanup preview to cancel')
        self.plan_id(body['planId'])
        with self.control, self.lifecycle.control:
            with self.db() as db:
                plan = db.execute('SELECT * FROM library_space_plans WHERE id=?',(body['planId'],)).fetchone()
            if not plan or plan['state'] == 'cancelled':
                return dict(cancelled=True)
            if plan['state'] != 'draft':
                raise ValueError('This batch has already started. Use its batch report to manage it')
            if plan['lifecycle_id']:
                with self.lifecycle.db() as db:
                    native = db.execute('SELECT state FROM lifecycle_plans WHERE id=?',(plan['lifecycle_id'],)).fetchone()
                    if native and native['state'] not in ('draft','cancelled'):
                        raise ValueError('The cloud batch has already started')
                    db.execute("UPDATE lifecycle_plans SET state='cancelled',message='Unused recovery preview cancelled.' WHERE id=? AND state='draft'",(plan['lifecycle_id'],))
                    db.execute('INSERT OR REPLACE INTO lifecycle_hidden_plans VALUES(?,?)',(plan['lifecycle_id'],time.time()))
            with self.db() as db:
                db.execute("UPDATE library_space_plans SET state='cancelled',message='Preview cancelled.' WHERE id=? AND state='draft'",(plan['id'],))
            return dict(cancelled=True)

    def manifest(self, plan_id):
        self.plan_id(plan_id)
        with self.db() as db:
            plan = db.execute('SELECT selection FROM library_space_plans WHERE id=?', (plan_id,)).fetchone()
        if not plan:
            raise ValueError('Cleanup preview was not found')
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(('Device','File','Captured epoch','Bytes','SHA-256'))
        for row in json.loads(plan['selection']):
            writer.writerow((row['camera'],row['name'],row['epoch'],row['bytes'],row['sha']))
        return output.getvalue().encode('utf-8-sig')

    @staticmethod
    def plan_id(value):
        if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}', value):
            raise ValueError('Choose a valid cleanup preview')

    def delete_next(self):
        with self.db() as db:
            plan = db.execute("SELECT * FROM library_space_plans WHERE action='delete_local' AND state IN ('queued','running') ORDER BY created LIMIT 1").fetchone()
        if not plan:
            return False
        rows = json.loads(plan['selection'])
        index = plan['progress']
        if index >= len(rows):
            with self.db() as db:
                message = f'Reviewed local batch finished. {plan["skipped"]:,} files were already moved or removed. Cloud copies preserved.'
                db.execute("UPDATE library_space_plans SET state='complete',message=? WHERE id=?", (message,plan['id']))
            return True
        row = rows[index]
        try:
            with self.lifecycle.control:
                with self.lifecycle.db() as db:
                    current = db.execute('SELECT * FROM files WHERE camera=? AND id=?', (row['camera'],row['id'])).fetchone()
                    if current:
                        self.lifecycle.current(db,row)
                        stem = Path(row['name']).stem
                        metadata_names = [stem + suffix for suffix in ('.json','.analysis.json','.companion.analysis.json','.companion.json')]
                        metadata = db.execute('SELECT bytes FROM files WHERE camera=? AND kind=? AND name IN (?,?,?,?)',
                                              (row['camera'],row['kind'],*metadata_names)).fetchall()
                        pending_bytes = row['bytes'] + sum(member['bytes'] for member in metadata)
                        with self.db() as progress_db:
                            progress_db.execute('UPDATE library_space_plans SET pending_bytes=? WHERE id=? AND progress=?',
                                                (pending_bytes,plan['id'],index))
                    elif not db.execute('SELECT 1 FROM library_item_deletions WHERE camera=? AND id=?', (row['camera'],row['id'])).fetchone():
                        with self.db() as progress_db:
                            progress_db.execute("UPDATE library_space_plans SET state='running',progress=?,skipped=skipped+1,pending_bytes=0,message='A file was already moved or removed by another workflow.' WHERE id=? AND progress=?",(index+1,plan['id'],index))
                        return True
                result, code = library_items.delete_selected(self.ns, dict(confirmed=True, items=[{k:row[k] for k in ('camera','id','sha','bytes')}]))
            if code != 200 or result.get('partial'):
                if result.get('freedBytes'):
                    with self.db() as db:
                        db.execute('UPDATE library_space_plans SET freed=freed+? WHERE id=? AND progress=?',(result['freedBytes'],plan['id'],index))
                raise ValueError(result.get('message') or 'Review the remaining files before retrying')
            with self.db() as db:
                credit = result['freedBytes']
                if not current and result.get('alreadyDeleted'):
                    credit = plan['pending_bytes']
                db.execute("UPDATE library_space_plans SET state='running',progress=?,freed=freed+?,pending_bytes=0,message=? WHERE id=? AND progress=?",
                           (index+1,credit,'Removing reviewed local files. Cloud copies preserved.',plan['id'],index))
        except library_items.Refused as error:
            if str(error) in ('Another cleanup is running. Please retry shortly','An archive transfer is finishing. Please retry shortly',
                              'An older preview worker is finishing. Nothing was deleted; retry shortly'):
                return False
            with self.db() as db:
                db.execute("UPDATE library_space_plans SET state='failed',error=?,message='Cleanup stopped. Review the remaining files.' WHERE id=?", (str(error)[:240],plan['id']))
        except (OSError, ValueError, sqlite3.Error) as error:
            with self.db() as db:
                db.execute("UPDATE library_space_plans SET state='failed',error=?,message='Cleanup stopped. Review the remaining files.' WHERE id=?", (str(error)[:240],plan['id']))
        return True

    def loop(self):
        while True:
            try:
                if not self.ns['CFG'].get('central'):
                    time.sleep(1)
                    continue
                worked = self.delete_next()
            except (OSError, sqlite3.Error):
                worked = False
            time.sleep(.05 if worked else 1)


def install(handler, ns):
    recovery = Recovery(ns)
    ns['library_space_recovery'] = recovery
    old_get, old_post, old_main = handler.do_GET, handler.do_POST, ns['main']

    def path(request):
        parsed = urllib.parse.urlsplit(request.path)
        prefix = ns['CFG'].get('publicPath','')
        value = parsed.path[len(prefix):] if prefix and parsed.path.startswith(prefix+'/') else parsed.path
        return value, urllib.parse.parse_qs(parsed.query)

    def get(request):
        route, query = path(request)
        if route not in ('/library/space-status','/library/space-manifest'):
            return old_get(request)
        if not ns['CFG'].get('central'):
            return request.json({'error':'Space recovery is hosted by the main Library'},404)
        try:
            if route.endswith('space-status'):
                return request.json(recovery.status(query.get('job',[''])[0]))
            body = recovery.manifest(query.get('plan',[''])[0])
            request.send_response(200)
            request.send_header('Content-Type','text/csv; charset=utf-8')
            request.send_header('Content-Disposition','attachment; filename="ccc-space-recovery.csv"')
            request.send_header('Content-Length',str(len(body)))
            request.send_header('Cache-Control','no-store')
            request.end_headers()
            return request.wfile.write(body)
        except (ValueError, OSError) as error:
            return request.json({'error':str(error)[:240]},400)

    def post(request):
        route, _ = path(request)
        if route not in ('/library/space-preview','/library/space-run','/library/space-cancel'):
            return old_post(request)
        if not ns['CFG'].get('central'):
            return request.json({'error':'Space recovery is hosted by the main Library'},404)
        if not ns['_same_site_json_request'](request.headers):
            return request.json({'error':'Same-site JSON required'},403)
        try:
            size = int(request.headers.get('Content-Length','0'))
            if not 1 <= size <= 4096:
                raise ValueError('The selection request is too large')
            value = json.loads(request.rfile.read(size))
            if route.endswith('space-preview'):
                return request.json(recovery.preview(value))
            if route.endswith('space-cancel'):
                return request.json(recovery.cancel_review(value))
            return request.json(recovery.start(value),202)
        except (ValueError, TypeError, library_items.Refused) as error:
            return request.json({'error':str(error)[:240]},400)
        except (OSError, sqlite3.Error):
            return request.json({'error':'Storage recovery is temporarily unavailable. Retry after checking the recording drive.'},503)

    def main():
        threading.Thread(target=recovery.loop,daemon=True,name='library-space-recovery').start()
        return old_main()
    handler.do_GET, handler.do_POST, ns['main'] = get, post, main
