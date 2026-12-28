"""Revision-bound item properties and targeted archive deletion (never devices)."""
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import threading
import time
import urllib.parse
from contextlib import ExitStack
from pathlib import Path

MAX_SELECTION = 500
MAX_BODY = 256 * 1024
PROBES = threading.BoundedSemaphore(2)


class Refused(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def ensure(db):
    db.execute('CREATE TABLE IF NOT EXISTS library_item_deletions(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,sha TEXT,deleted_epoch REAL,PRIMARY KEY(camera,id))')
    db.execute('CREATE TABLE IF NOT EXISTS media_properties(camera TEXT,id TEXT,sha TEXT,bytes INTEGER,mtime INTEGER,payload TEXT,PRIMARY KEY(camera,id))')


def identity(item):
    if (not isinstance(item, dict) or not isinstance(item.get('camera'), str) or not isinstance(item.get('id'), str)
            or not re.fullmatch(r'[a-z0-9_-]{1,40}', item['camera']) or not re.fullmatch(r'[a-f0-9]{64}', item['id'])):
        raise Refused('Invalid library item identity', 400)
    return item['camera'], item['id']


def visible(row):
    return (row['kind'] == 'photos' and row['name'].lower().endswith(('.jpg', '.jpeg'))
            or row['kind'] == 'videos' and row['name'].lower().endswith(('.mp4', '.mkv', '.webm', '.avi')))


def checked_path(ns, root, row):
    rel = ns['_catalog_path_parts'](row)
    if any(root.joinpath(*rel.parts[:i]).is_symlink() for i in range(1, len(rel.parts) + 1)):
        raise Refused('Unsafe archive path; no selected media was deleted')
    path = root.joinpath(*rel.parts)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != row['bytes']:
        raise Refused('Archive file changed; refresh the Library before deleting')
    return path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def suppressed(db, camera, item):
    ensure(db)
    row = db.execute('SELECT * FROM library_item_deletions WHERE camera=? AND id=?', (camera, item['id'])).fetchone()
    return bool(row and all(str(row[k]) == str(item[k]) for k in ('name', 'kind', 'bytes', 'mtime')))


def forget(db, row, tables):
    for table in ('media_analysis', 'media_source_analysis', 'media_orientation', 'media_properties', 'coral_requests'):
        if table in tables:
            db.execute('DELETE FROM '+table+' WHERE camera=? AND id=?', (row['camera'], row['id']))
    db.execute('DELETE FROM files WHERE camera=? AND id=?', (row['camera'], row['id']))


def properties(ns, camera, media_id):
    identity({'camera': camera, 'id': media_id})
    with ns['database']() as db:
        ensure(db)
        row = db.execute('SELECT * FROM files WHERE camera=? AND id=?', (camera, media_id)).fetchone()
        if row is None or not visible(row):
            raise Refused('This Library item is no longer available', 404)
        cached = db.execute('SELECT * FROM media_properties WHERE camera=? AND id=?', (camera, media_id)).fetchone()
        if cached and all(cached[k] == row[k] for k in ('sha', 'bytes', 'mtime')):
            return json.loads(cached['payload'])
        result = {'camera': camera, 'id': media_id, 'sha': row['sha'], 'name': row['name'],
                  'bytes': row['bytes'], 'capturedEpoch': row['epoch'], 'kind': row['kind'],
                  'available': False, 'note': 'Technical properties are temporarily unavailable. Original media is preserved.'}
        if not PROBES.acquire(blocking=False):
            return result
        try:
            with ns['external'](require_reserve=False) as root:
                path, _ = checked_path(ns, root, row)
                with path.open('rb') as source:
                    # Pin the exact opened inode through the read-only probe.
                    target = str(path) if os.name == 'nt' else '/proc/self/fd/' + str(source.fileno())
                    options = {} if os.name == 'nt' else {'pass_fds': (source.fileno(),)}
                    process = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                        'format=format_name,duration,bit_rate:stream=codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels',
                        '-of', 'json', target], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        text=True, timeout=8, **options)
                if process.returncode or len(process.stdout) > 65536:
                    return result
                raw = json.loads(process.stdout)
                video = next((x for x in raw.get('streams', []) if x.get('codec_type') == 'video'), {})
                audio = next((x for x in raw.get('streams', []) if x.get('codec_type') == 'audio'), {})
                def number(value):
                    try:
                        parts = str(value).split('/')
                        n = float(parts[0]) / float(parts[1]) if len(parts) == 2 else float(value)
                        return n if math.isfinite(n) and n >= 0 else None
                    except (ValueError, TypeError, ZeroDivisionError):
                        return None
                result.update(available=True, note='', width=number(video.get('width')),
                    height=number(video.get('height')), fps=number(video.get('avg_frame_rate')),
                    durationSeconds=number(raw.get('format', {}).get('duration')),
                    bitRate=number(raw.get('format', {}).get('bit_rate')),
                    container=raw.get('format', {}).get('format_name', ''), videoCodec=video.get('codec_name', ''),
                    audioCodec=audio.get('codec_name', ''), audioChannels=number(audio.get('channels')),
                    audioSampleRate=number(audio.get('sample_rate')))
                db.execute('INSERT OR REPLACE INTO media_properties VALUES(?,?,?,?,?,?)',
                    (camera, media_id, row['sha'], row['bytes'], row['mtime'], json.dumps(result)))
                return result
        except (OSError, ValueError, subprocess.SubprocessError):
            return result
        finally:
            PROBES.release()


def delete_selected(ns, payload):
    if not isinstance(payload, dict) or set(payload) != {'items', 'confirmed'} or payload['confirmed'] is not True:
        raise Refused('Review and confirm the selected Library items first', 400)
    items = payload['items']
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_SELECTION:
        raise Refused('Select between 1 and 500 Library items', 400)
    keys = []
    for item in items:
        key = identity(item)
        if (set(item) != {'camera', 'id', 'sha', 'bytes'} or not re.fullmatch(r'[a-f0-9]{64}', str(item.get('sha', '')))
                or type(item.get('bytes')) is not int or not 0 <= item['bytes'] <= 8 * 1024**3 or key in keys):
            raise Refused('Invalid or duplicate selection; refresh the Library', 400)
        keys.append(key)
    with ExitStack() as stack:
        if not ns['PURGE_LOCK'].acquire(blocking=False):
            raise Refused('Another cleanup is running. Please retry shortly')
        stack.callback(ns['PURGE_LOCK'].release)
        if not ns['LIBRARY_LOCK'].acquire(timeout=3):
            raise Refused('An archive transfer is finishing. Please retry shortly')
        stack.callback(ns['LIBRARY_LOCK'].release)
        root = stack.enter_context(ns['external'](require_reserve=False))
        db = stack.enter_context(ns['database']())
        ensure(db)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        plans, already, planned = [], [], set()
        for item, key in zip(items, keys):
            row = db.execute('SELECT * FROM files WHERE camera=? AND id=?', key).fetchone()
            if row is None:
                old = db.execute('SELECT sha,bytes FROM library_item_deletions WHERE camera=? AND id=?', key).fetchone()
                if old and old['sha'] == item['sha'] and old['bytes'] == item['bytes']:
                    already.append(item); continue
                raise Refused('A selected item is no longer available. Nothing was deleted; refresh the Library')
            if not visible(row) or row['sha'] != item['sha'] or row['bytes'] != item['bytes']:
                raise Refused('A selected recording changed. Nothing was deleted; refresh the Library')
            try:
                checked_path(ns, root, row)
            except FileNotFoundError:
                old = db.execute('SELECT * FROM library_item_deletions WHERE camera=? AND id=?', key).fetchone()
                if old and all(old[k] == row[k] for k in ('sha', 'bytes', 'mtime', 'name', 'kind')):
                    # Recover a restart between unlink and catalog commit. This
                    # never removes a file: the original is already absent.
                    forget(db, row, tables)
                    already.append(item); continue
                raise
            stem = Path(row['name']).stem
            names = [stem + suffix for suffix in ('.json', '.analysis.json', '.companion.analysis.json', '.companion.json')]
            related = list(db.execute('SELECT * FROM files WHERE camera=? AND kind=? AND name IN (?,?,?,?)',
                (row['camera'], row['kind'], *names)))
            # A JPG and a JPEG can share a metadata stem. Unlink that sidecar
            # once, even when both originals are in the same reviewed batch.
            entries = [entry for entry in [*related, row] if (entry['camera'], entry['id']) not in planned]
            plan = [(entry, *checked_path(ns, root, entry)) for entry in entries]
            planned.update((entry['camera'], entry['id']) for entry in entries)
            plans.append((item, plan))
        # Validate the WHOLE reviewed batch before interrupting any work. The
        # shared pool durably cancels only these exact revisions and fences
        # publication under LIBRARY_LOCK; deletion takes priority over encoding.
        cancel = ns.get('cancel_library_preparation')
        if cancel:
            cancel([row for _, plan in plans for row, _, _ in plan])
        with ns['PLAY_JOBS_LOCK']:
            for _, plan in plans:
                for row, _, _ in plan:
                    if any(k.startswith(row['id'] + '.') and v.get('state') in ('queued', 'preparing') for k, v in ns['PLAY_JOBS'].items()):
                        # An older, non-cancellable encoder must retain its
                        # safety guard. Never silently unlink underneath it.
                        raise Refused('An older preview worker is finishing. Nothing was deleted; retry shortly')
        db.commit()
        deleted, freed = [], 0
        for item, plan in plans:
            try:
                for row, path, signature in plan:
                    _, current = checked_path(ns, root, row)
                    if current != signature:
                        raise Refused('Archive file changed during cleanup')
                    # Commit suppression BEFORE unlink so a restart cannot re-import it.
                    db.execute('INSERT OR REPLACE INTO library_item_deletions VALUES(?,?,?,?,?,?,?,?)',
                        tuple(row[k] for k in ('camera', 'id', 'name', 'kind', 'bytes', 'mtime', 'sha')) + (time.time(),))
                    db.commit()
                    path.unlink(); freed += row['bytes']
                    forget(db, row, tables)
                    db.commit()
                    if row['id'] == item['id']:
                        deleted.append(item)
                    for directory in (ns['THUMB_CACHE'], ns['PLAY_CACHE']):
                        if directory.is_symlink():
                            continue
                        for cache in directory.glob(row['id'] + '.*'):
                            if (re.fullmatch(re.escape(row['id']) + r'(?:\.[a-f0-9]{20})?(?:\.fast)?\.(?:jpg|mp4)', cache.name)
                                    and cache.is_file() and not cache.is_symlink()):
                                cache.unlink()
            except (OSError, Refused, sqlite3.Error) as error:
                db.rollback()
                return {'deleted': deleted, 'alreadyDeleted': already, 'freedBytes': freed,
                        'partial': True, 'message': 'Cleanup stopped: '+str(error)[:160]}, 207
        return {'deleted': deleted, 'alreadyDeleted': already, 'freedBytes': freed, 'partial': False,
                'message': 'Selected Library items deleted. Other recordings and camera settings were not changed.'}, 200


def install(handler, ns):
    old_get, old_post, old_copy = handler.do_GET, handler.do_POST, ns['_copy_item_unlocked']
    def copy(db, camera, item, remote=None):
        return False if suppressed(db, camera, item) else old_copy(db, camera, item, remote)
    ns['_copy_item_unlocked'] = copy
    def path(request):
        parsed = urllib.parse.urlsplit(request.path)
        prefix = ns['CFG'].get('publicPath', '')
        return parsed.path[len(prefix):] if prefix and parsed.path.startswith(prefix+'/') else parsed.path
    def get(request):
        if path(request) != '/library/item':
            return old_get(request)
        if not ns['CFG'].get('central'):
            return request.json({'error': 'Library properties are hosted centrally'}, 404)
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(request.path).query)
            return request.json(properties(ns, q.get('camera', [''])[0], q.get('id', [''])[0]))
        except Refused as error:
            return request.json({'error': str(error)}, error.status)
        except Exception:
            return request.json({'error': 'Media properties unavailable. Original preserved.'}, 503)
    def post(request):
        if path(request) != '/library/delete':
            return old_post(request)
        if not ns['CFG'].get('central'):
            return request.json({'error': 'Library deletion is hosted centrally'}, 404)
        if not ns['_same_site_json_request'](request.headers):
            return request.json({'error': 'Same-site JSON required'}, 403)
        try:
            length = int(request.headers.get('Content-Length', '0'))
            if not 1 <= length <= MAX_BODY:
                raise Refused('Selection request is too large', 413)
            payload, status = delete_selected(ns, json.loads(request.rfile.read(length)))
            return request.json(payload, status)
        except Refused as error:
            return request.json({'error': str(error)}, error.status)
        except (TypeError, ValueError):
            return request.json({'error': 'Invalid selection request'}, 400)
        except Exception:
            return request.json({'error': 'Archive unavailable. Refresh the Library before retrying.'}, 503)
    handler.do_GET, handler.do_POST = get, post
