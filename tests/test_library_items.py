import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import library_items
import library_workload
import media_orientation
from test_native_mjpeg_recording import storage_bridge as bridge


class LibraryItemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'archive'
        self.root.mkdir()
        self.dbpath = self.base / 'catalog.sqlite'
        @contextmanager
        def database():
            db = sqlite3.connect(self.dbpath)
            db.row_factory = sqlite3.Row
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback(); raise
            finally:
                db.close()
        @contextmanager
        def external(require_reserve=True):
            self.assertFalse(require_reserve)
            yield self.root
        self.ns = dict(CFG={'central': True}, database=database, external=external,
                       _catalog_path_parts=bridge._catalog_path_parts, LIBRARY_LOCK=threading.RLock(),
                       PURGE_LOCK=threading.Lock(), PLAY_JOBS_LOCK=threading.Lock(), PLAY_JOBS={},
                       THUMB_CACHE=self.base / 'thumbs', PLAY_CACHE=self.base / 'playback')
        for key in ('THUMB_CACHE', 'PLAY_CACHE'):
            self.ns[key].mkdir()
        with database() as db:
            db.execute('CREATE TABLE files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))')
            for table in ('media_analysis', 'media_orientation', 'media_source_analysis', 'coral_requests'):
                db.execute('CREATE TABLE '+table+'(camera,id,payload)')

    def item(self, letter='a', name=None, kind='videos', camera='cm5'):
        media_id = letter * 64
        name = name or 'motion-cm5-20261017-220806.mkv'
        relative = f'{camera}/{kind}/2026-10-17/{media_id[:16]}-{name}'
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'test original media')
        data = dict(camera=camera, id=media_id, name=name, kind=kind, bytes=path.stat().st_size,
                    mtime=1792246086000000001, epoch=1792246086, path=relative, sha='c' * 64)
        with self.ns['database']() as db:
            db.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)', tuple(data.values()))
        return data, path

    def request(self, *items):
        return {'confirmed': True, 'items': [{k: item[k] for k in ('camera', 'id', 'sha', 'bytes')} for item in items]}

    def test_single_and_multi_delete_only_selected_media_sidecars_and_metadata(self):
        first, one = self.item()
        sidecar, side = self.item('d', 'motion-cm5-20261017-220806.json')
        second, two = self.item('b', 'history-20261017-220806-123-3.jpg', 'photos', 'pi3')
        other, keep = self.item('e', 'manual-cm5-20261017-220900.mkv')
        source = self.base / 'device-source.mkv'; source.write_bytes(b'untouched')
        with self.ns['database']() as db:
            for table in ('media_analysis', 'media_orientation', 'media_source_analysis', 'coral_requests'):
                db.execute('INSERT INTO '+table+' VALUES(?,?,?)', ('cm5', first['id'], '{}'))
        for folder in ('THUMB_CACHE', 'PLAY_CACHE'):
            (self.ns[folder] / (first['id'] + '.' + 'f' * 20 + '.mp4')).write_bytes(b'cache')
            (self.ns[folder] / (other['id'] + '.jpg')).write_bytes(b'keep')
        result, status = library_items.delete_selected(self.ns, self.request(first, second))
        self.assertEqual(status, 200); self.assertEqual(len(result['deleted']), 2)
        self.assertFalse(one.exists()); self.assertFalse(two.exists()); self.assertFalse(side.exists())
        self.assertTrue(keep.exists()); self.assertEqual(source.read_bytes(), b'untouched')
        self.assertEqual(result['freedBytes'], first['bytes'] + second['bytes'] + sidecar['bytes'])
        with self.ns['database']() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM files').fetchone()[0], 1)
            for table in ('media_analysis', 'media_orientation', 'media_source_analysis', 'coral_requests'):
                self.assertEqual(db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0], 0)
            self.assertTrue(library_items.suppressed(db, 'cm5', first))
            self.assertFalse(library_items.suppressed(db, 'cm5', dict(first, mtime=first['mtime'] + 1)))
        self.assertFalse(self.ns['PURGE_LOCK'].locked())

    def test_shared_sidecar_is_deleted_once_for_two_selected_photo_formats(self):
        one, first = self.item('a', 'capture.jpg', 'photos')
        two, second = self.item('b', 'capture.jpeg', 'photos')
        sidecar, side = self.item('d', 'capture.json', 'photos')
        result, status = library_items.delete_selected(self.ns, self.request(one, two))
        self.assertEqual(status, 200)
        self.assertEqual(len(result['deleted']), 2)
        self.assertEqual(result['freedBytes'], one['bytes'] + two['bytes'] + sidecar['bytes'])
        self.assertFalse(first.exists()); self.assertFalse(second.exists()); self.assertFalse(side.exists())

    def test_preflight_rejects_entire_batch_before_deleting_anything(self):
        first, one = self.item(); second, two = self.item('b', 'another.mkv')
        for modified in (dict(second, sha='d' * 64), dict(second, id='f' * 64)):
            with self.assertRaises(library_items.Refused):
                library_items.delete_selected(self.ns, self.request(first, modified))
            self.assertTrue(one.exists()); self.assertTrue(two.exists())
        two.write_bytes(b'changed size')
        with self.assertRaises(library_items.Refused):
            library_items.delete_selected(self.ns, self.request(first, second))
        self.assertTrue(one.exists())

    def test_unsafe_catalog_paths_and_symlinks_are_refused_without_unlink(self):
        item, path = self.item()
        with self.ns['database']() as db:
            db.execute("UPDATE files SET path='../outside.mkv'")
        with self.assertRaises(OSError):
            library_items.delete_selected(self.ns, self.request(item))
        self.assertTrue(path.exists())
        with self.ns['database']() as db:
            db.execute('UPDATE files SET path=?', (item['path'],))
        original = Path.is_symlink
        with patch.object(Path, 'is_symlink', lambda p: p == path or original(p)):
            with self.assertRaises(library_items.Refused):
                library_items.delete_selected(self.ns, self.request(item))
        self.assertTrue(path.exists())

    def test_confirmation_validation_duplicates_and_batch_limits(self):
        item, path = self.item()
        for payload in ({'items': [item], 'confirmed': False}, self.request(item, item),
                        {'items': [], 'confirmed': True}, {'items': [item] * 501, 'confirmed': True},
                        self.request(dict(item, camera='*')), self.request(dict(item, id='../file'))):
            with self.assertRaises(library_items.Refused):
                library_items.delete_selected(self.ns, payload)
            self.assertTrue(path.exists())

    def test_drive_loss_cleanup_lock_and_active_preparation_preserve_items(self):
        item, path = self.item()
        self.ns['PURGE_LOCK'].acquire()
        with self.assertRaises(library_items.Refused): library_items.delete_selected(self.ns, self.request(item))
        self.ns['PURGE_LOCK'].release()
        self.ns['PLAY_JOBS'][item['id'] + '.cache'] = {'state': 'preparing'}
        with self.assertRaises(library_items.Refused): library_items.delete_selected(self.ns, self.request(item))
        self.ns['PLAY_JOBS'].clear()
        @contextmanager
        def offline(**_kwargs): raise OSError('Drive disconnected'); yield
        with patch.dict(self.ns, external=offline):
            with self.assertRaises(OSError): library_items.delete_selected(self.ns, self.request(item))
        self.assertTrue(path.exists()); self.assertFalse(self.ns['PURGE_LOCK'].locked())

    def test_safe_retry_is_idempotent_and_durable_tombstone_prevents_reimport(self):
        item, _ = self.item(); request = self.request(item)
        library_items.delete_selected(self.ns, request)
        result, status = library_items.delete_selected(self.ns, request)
        self.assertEqual(status, 200); self.assertEqual(result['deleted'], [])
        self.assertEqual(len(result['alreadyDeleted']), 1)
        class Handler:
            do_GET = do_POST = lambda self: None
        copied = []
        self.ns['_copy_item_unlocked'] = lambda *args: copied.append(args)
        library_items.install(Handler, self.ns)
        with self.ns['database']() as db:
            self.assertIs(self.ns['_copy_item_unlocked'](db, 'cm5', item), False)
        self.assertFalse(copied)

    def test_true_zero_byte_recording_can_be_deleted_without_relaxing_revision_checks(self):
        item,path=self.item();path.write_bytes(b'');item['bytes']=0
        with self.ns['database']() as db:db.execute('UPDATE files SET bytes=0')
        result,status=library_items.delete_selected(self.ns,self.request(item))
        self.assertEqual(status,200);self.assertEqual(result['freedBytes'],0)
        self.assertEqual(len(result['deleted']),1);self.assertFalse(path.exists())
        with self.ns['database']() as db:self.assertTrue(library_items.suppressed(db,item['camera'],item))

    def test_verified_deletion_cancels_queued_and_active_pool_jobs_but_preserves_other_items(self):
        item,path=self.item();other,keep=self.item('b','keep.mkv')
        self.ns.update(BASE=self.base,media_orientation=media_orientation)
        queue=library_workload.Pool(self.ns,self.base/'pool.json',autostart=False)
        class Handler:
            def video_cache(_self,row):
                key=row['id']+'.'+'d'*20
                return {'available':False},key,self.root/row['path'],self.ns['PLAY_CACHE']/(key+'.mp4'),None
        for row in (item,other):
            for tier in ('fast','full'):queue.ensure(Handler(),row,tier)
        self.ns['cancel_library_preparation']=queue.cancel
        with queue.db() as db:db.execute("UPDATE jobs SET state='running' WHERE id=?",(item['id'],))
        result,status=library_items.delete_selected(self.ns,self.request(item))
        self.assertEqual(status,200);self.assertEqual(len(result['deleted']),1)
        self.assertFalse(path.exists());self.assertTrue(keep.exists())
        with queue.db() as db:
            self.assertEqual({r[0] for r in db.execute('SELECT state FROM jobs WHERE id=?',(item['id'],))},{'cancelled'})
            self.assertEqual({r[0] for r in db.execute('SELECT state FROM jobs WHERE id=?',(other['id'],))},{'queued'})
        self.assertEqual(queue.ensure(Handler(),item)[1],404)

    def test_entire_batch_preflight_finishes_before_cancelling_any_preview(self):
        one,first=self.item();two,second=self.item('b','other.mkv')
        cancelled=[];self.ns['cancel_library_preparation']=lambda rows:cancelled.extend(rows)
        second.write_bytes(b'changed')
        with self.assertRaises(library_items.Refused):library_items.delete_selected(self.ns,self.request(one,two))
        self.assertFalse(cancelled);self.assertTrue(first.exists());self.assertTrue(second.exists())

    def test_partial_disk_failure_reports_actual_progress_and_does_not_delete_other_rows(self):
        first, one = self.item(); second, two = self.item('b', 'other.mkv')
        unlink = Path.unlink
        def fail(path, *args, **kwargs):
            if path == two: raise OSError('Disk failed')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail):
            result, status = library_items.delete_selected(self.ns, self.request(first, second))
        self.assertEqual(status, 207); self.assertTrue(result['partial'])
        self.assertEqual([r['id'] for r in result['deleted']], [first['id']])
        self.assertFalse(one.exists()); self.assertTrue(two.exists())

    def test_retry_recovers_interruption_after_unlink_without_deleting_other_media(self):
        item, path = self.item(); other, keep = self.item('b', 'keep.mkv')
        with self.ns['database']() as db:
            library_items.ensure(db)
            db.execute('INSERT INTO library_item_deletions VALUES(?,?,?,?,?,?,?,?)',
                       tuple(item[k] for k in ('camera', 'id', 'name', 'kind', 'bytes', 'mtime', 'sha')) + (1,))
        path.unlink()
        result, status = library_items.delete_selected(self.ns, self.request(item))
        self.assertEqual(status, 200); self.assertEqual(len(result['alreadyDeleted']), 1)
        self.assertTrue(keep.exists())
        with self.ns['database']() as db:
            self.assertIsNone(db.execute('SELECT * FROM files WHERE id=?', (item['id'],)).fetchone())

    def test_properties_probe_original_resolution_codecs_fps_audio_and_cache_exact_revision(self):
        item, path = self.item()
        output = {'streams': [{'codec_type': 'video', 'codec_name': 'mjpeg', 'width': 3864, 'height': 2192,
                               'avg_frame_rate': '30000/1001'}, {'codec_type': 'audio', 'codec_name': 'pcm_s16le', 'channels': 2, 'sample_rate': '48000'}],
                  'format': {'format_name': 'matroska,webm', 'duration': '15.015', 'bit_rate': '260000000'}}
        with patch.object(library_items.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=json.dumps(output))) as run:
            details = library_items.properties(self.ns, 'cm5', item['id'])
            again = library_items.properties(self.ns, 'cm5', item['id'])
        self.assertEqual(run.call_count, 1); self.assertEqual(details, again)
        self.assertEqual(details['width'], 3864); self.assertEqual(details['height'], 2192)
        self.assertAlmostEqual(details['fps'], 29.97002997)
        self.assertEqual(details['bytes'], path.stat().st_size)
        self.assertEqual(details['videoCodec'], 'mjpeg'); self.assertEqual(details['audioChannels'], 2)
        self.assertEqual(details['durationSeconds'], 15.015); self.assertEqual(details['audioSampleRate'], 48000)
        self.assertIn('-show_entries', run.call_args.args[0])

    def test_probe_failure_is_honest_and_never_modifies_original(self):
        item, path = self.item(); before = path.read_bytes()
        with patch.object(library_items.subprocess, 'run', side_effect=OSError('no ffprobe')):
            details = library_items.properties(self.ns, 'cm5', item['id'])
        self.assertFalse(details['available']); self.assertEqual(details['bytes'], len(before))
        self.assertEqual(path.read_bytes(), before)

    def test_route_requires_same_site_json_bounded_body_and_central_host(self):
        class Handler:
            do_GET = do_POST = lambda self: setattr(self, 'result', ('fallback',))
            def json(self, payload, status=200): self.result = (status, payload)
        self.ns['_copy_item_unlocked'] = lambda *args: True
        self.ns['_same_site_json_request'] = lambda headers: headers.get('Origin') == 'http://ccc'
        self.ns['CFG']['publicPath'] = '/storage'
        library_items.install(Handler, self.ns)
        request = Handler(); request.path = '/storage/library/delete'; request.rfile = io.BytesIO(b'{}')
        request.headers = {'Origin': 'http://evil', 'Content-Length': '2'}; request.do_POST()
        self.assertEqual(request.result[0], 403)
        request.headers = {'Origin': 'http://ccc', 'Content-Length': str(library_items.MAX_BODY + 1)}; request.do_POST()
        self.assertEqual(request.result[0], 413)
        request.path = '/storage/unrelated'; request.do_POST(); self.assertEqual(request.result, ('fallback',))
        self.ns['CFG']['central'] = False; request.path = '/storage/library/delete'; request.do_POST()
        self.assertEqual(request.result[0], 404)


class LibraryProxyTests(unittest.TestCase):
    def test_properties_and_deletion_use_only_fixed_routes_with_bounded_json_and_origin(self):
        import storage_routes
        class Handler:
            def do_GET(self): self.result = ('fallback',)
            do_POST = do_GET
            def send_bytes(self, status, kind, body): self.result = (status, kind, body)
            def send_response(self, status): self.result = (status,)
            def send_header(self, *args): pass
            def end_headers(self): pass
        storage_routes.install(Handler, Path('.'))
        class Response:
            status = 200
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, *_): return b''
        request = Handler(); request.path = '/storage/library/delete'
        request.headers = {'Content-Length': '4096', 'Content-Type': 'application/json', 'Origin': 'http://ccc', 'Host': 'ccc'}
        request.rfile = io.BytesIO(b' ' * 4096); request.wfile = io.BytesIO()
        request.connection = SimpleNamespace(settimeout=lambda _: None)
        with patch.object(storage_routes.urllib.request, 'urlopen', return_value=Response()) as remote:
            request.do_POST()
            sent = remote.call_args.args[0]
            self.assertEqual(sent.full_url, 'http://127.0.0.1:8098/library/delete')
            self.assertEqual(sent.get_header('Origin'), 'http://ccc')
            self.assertEqual(sent.get_header('X-forwarded-host'), 'ccc')
            self.assertEqual(len(sent.data), 4096)
            self.assertEqual(remote.call_args.kwargs['timeout'], 120)
            request.path = '/storage/library/item?camera=cm5&id=' + 'a' * 64
            request.do_GET(); self.assertIn('/library/item?camera=cm5', remote.call_args.args[0].full_url)
            request.path = '/storage/library/delete'; request.headers['Content-Length'] = str(library_items.MAX_BODY + 1)
            request.do_POST(); self.assertEqual(request.result[0], 413)
            request.headers['Content-Length'] = 'invalid'; request.do_POST(); self.assertEqual(request.result[0], 400)
            request.path = '/storage/library/other'; request.do_POST(); self.assertEqual(request.result, ('fallback',))


if __name__ == '__main__': unittest.main()
