import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "deploy/pi4/app"))


def import_coral_analyzer():
    """Load the worker without requiring Coral hardware on the test machine."""
    names = (
        "pycoral", "pycoral.adapters", "pycoral.adapters.common",
        "pycoral.adapters.detect", "pycoral.utils", "pycoral.utils.dataset",
        "pycoral.utils.edgetpu",
    )
    modules = {name: types.ModuleType(name) for name in names}
    modules["pycoral.adapters"].common = modules["pycoral.adapters.common"]
    modules["pycoral.adapters"].detect = modules["pycoral.adapters.detect"]
    modules["pycoral.utils"].dataset = modules["pycoral.utils.dataset"]
    modules["pycoral.utils"].edgetpu = modules["pycoral.utils.edgetpu"]
    modules["pycoral.utils.dataset"].read_label_file = lambda _path: {}
    modules["pycoral.utils.edgetpu"].make_interpreter = lambda _path: None
    spec = importlib.util.spec_from_file_location(
        "coral_analyze_under_test", PROJECT / "deploy/pi4/app/coral_analyze.py"
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


coral = import_coral_analyzer()


class FakeAnalyzer:
    def __init__(self):
        self.paths = []
        self.frames = 0

    def analyze(self, path):
        self.paths.append(Path(path))
        return {"accelerator": "coral", "detections": [
            {"label": "person", "classId": 0, "confidence": 0.9,
             "box": [1, 2, 30, 40], "boxNormalized": [0.1, 0.1, 0.5, 0.5]}
        ]}

    def analyze_bytes(self, _data):
        self.frames += 1
        return {"sourceWidth": 320, "sourceHeight": 240,
                "detections": [{"label": "car", "boxNormalized": [0.2, 0.2, 0.7, 0.8]}]}


class CoralMetadataTests(unittest.TestCase):
    def test_new_media_precedes_legacy_refresh_and_current_results_are_never_requeued(self):
        for order,expected in (('oldest','1'*64),('newest','2'*64)):
            with self.subTest(order=order),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)/'camera-library';catalog=Path(directory)/'catalog.sqlite';db=sqlite3.connect(catalog)
                db.execute('CREATE TABLE files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))')
                coral._ensure_analysis_table(db)
                for index,epoch,version in ((1,100,None),(2,200,None),(3,9999,1),(4,20000,2)):
                    identity=str(index)*64;name='sample-'+str(index)+'.jpg';relative=Path('cm5')/'photos'/'2026-10-25'/(identity[:16]+'-'+name)
                    path=root/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'unchanged original');os.utime(path,(time.time()-60,time.time()-60))
                    sha=hashlib.sha256(path.read_bytes()).hexdigest();db.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)',('cm5',identity,name,'photos',path.stat().st_size,10,epoch,relative.as_posix(),sha))
                    if version is not None:db.execute('INSERT INTO media_analysis VALUES(?,?,?,?,?,?,?)',('cm5',identity,sha,path.stat().st_size,10,json.dumps({'analysisVersion':version,'labels':['existing']}),1))
                db.commit();db.close();analyzer=FakeAnalyzer()
                result=coral.analyze_next_library_media(analyzer,root,catalog,order=order)
                self.assertEqual(result['id'],expected)
                self.assertEqual(len(analyzer.paths),1)
                with closing(sqlite3.connect(catalog)) as db, db:
                    for identity in ('3'*64,'4'*64):self.assertEqual(json.loads(db.execute('SELECT payload FROM media_analysis WHERE id=?',(identity,)).fetchone()[0])['labels'],['existing'])

    def test_shared_interpreter_serializes_foreground_and_archive_inference(self):
        analyzer = coral.Analyzer.__new__(coral.Analyzer)
        analyzer.inference_lock = threading.Lock()
        analyzer.threshold = 0.45
        analyzer.labels = {}
        active = 0
        maximum_active = 0
        state_lock = threading.Lock()

        class SharedInterpreter:
            def invoke(self):
                nonlocal active, maximum_active
                with state_lock:
                    active += 1
                    maximum_active = max(maximum_active, active)
                time.sleep(0.03)
                with state_lock:
                    active -= 1

        analyzer.interpreter = SharedInterpreter()
        image = SimpleNamespace(size=(64, 48), convert=lambda _mode: image)
        with patch.object(coral.common, "set_resized_input", return_value=(None, 1.0), create=True), \
             patch.object(coral.detect, "get_objects", return_value=[], create=True):
            workers = [threading.Thread(target=analyzer._analyze_image, args=(image,)) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=2)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(maximum_active, 1)

    def test_video_samples_are_bounded_and_avoid_clip_edges(self):
        offsets = coral.video_sample_times(180, limit=8)
        self.assertEqual(len(offsets), 8)
        self.assertEqual(offsets, sorted(offsets))
        self.assertGreater(offsets[0], 0)
        self.assertLess(offsets[-1], 180)
        self.assertEqual(coral.video_sample_times(0), [0.0])

    def test_low_fps_empty_tail_retries_the_actual_last_timestamp_without_partial_success(self):
        jpeg=b'\xff\xd8'+b'x'*1200+b'\xff\xd9'
        seeks=[]
        def run(command,**options):
            if command[3]=='ffprobe':return SimpleNamespace(stdout='13')
            offset=float(command[command.index('-ss')+1]);seeks.append(offset)
            return SimpleNamespace(stdout=jpeg if offset<=12.5 else b'')
        with patch.object(coral.subprocess,'run',side_effect=run),patch.object(coral,'last_video_frame_time',return_value=12.5) as tail:
            result=coral.analyze_video(FakeAnalyzer(),Path('legacy-2fps.mkv'),max_frames=32)
        self.assertTrue(result['complete'])
        self.assertEqual(result['sampling']['sampledFrames'],26)
        self.assertEqual(result['frames'][-1]['offsetSeconds'],12.5)
        self.assertEqual(seeks[-2:],[12.75,12.5]);tail.assert_called_once()

    def test_unreadable_or_non_tail_empty_sample_remains_incomplete(self):
        jpeg=b'\xff\xd8'+b'x'*1200+b'\xff\xd9'
        for last in (None,1.9):
            with self.subTest(last=last):
                with patch.object(coral.subprocess,'run',side_effect=[SimpleNamespace(stdout='2'),SimpleNamespace(stdout=jpeg),SimpleNamespace(stdout=jpeg),SimpleNamespace(stdout=jpeg),SimpleNamespace(stdout=b'')]),patch.object(coral,'last_video_frame_time',return_value=last):
                    result=coral.analyze_video(FakeAnalyzer(),Path('unreadable.mkv'),max_frames=4)
                self.assertFalse(result['complete']);self.assertEqual(result['sampling']['sampledFrames'],3)
        with patch.object(coral.subprocess,'run',side_effect=[SimpleNamespace(stdout='0'),SimpleNamespace(stdout=b'')]),patch.object(coral,'last_video_frame_time') as tail:
            self.assertFalse(coral.analyze_video(FakeAnalyzer(),Path('unknown.mkv'))['complete'])
            tail.assert_not_called()

    def test_vfr_tail_keeps_exact_presentation_time_and_never_rounds_seek_past_it(self):
        jpeg=b'\xff\xd8'+b'x'*1200+b'\xff\xd9';seeks=[]
        def run(command,**options):
            if command[3]=='ffprobe':return SimpleNamespace(stdout='2')
            offset=float(command[command.index('-ss')+1]);seeks.append(offset)
            return SimpleNamespace(stdout=jpeg if offset<=1.5431238 else b'')
        with patch.object(coral.subprocess,'run',side_effect=run),patch.object(coral,'last_video_frame_time',return_value=1.5431238):
            result=coral.analyze_video(FakeAnalyzer(),Path('vfr.mkv'),max_frames=4)
        self.assertTrue(result['complete']);self.assertEqual(result['frames'][-1]['offsetSeconds'],1.5431238)
        self.assertEqual(seeks[-1],1.543123)

    def test_tail_timestamp_parser_preserves_vfr_pts_and_rejects_missing_or_malformed_data(self):
        for lines,expected in (
            ('pts_time=11.5|dts_time=11.5\npts_time=12.5|dts_time=12.5\n',12.5),
            ('pts_time=11.37|dts_time=11.3\npts_time=12.843|dts_time=12.5\n',12.843),
            ('pts_time=N/A|dts_time=N/A\npts_time=nan\npts_time=99\n',None),
            ('pts_time='+('9'*5000),None)):
            child=Mock(stdout=io.StringIO(lines));child.wait.return_value=0;child.poll.return_value=0
            with self.subTest(expected=expected),patch.object(coral.subprocess,'Popen',return_value=child):
                self.assertEqual(coral.last_video_frame_time(Path('tail.mkv'),13),expected)
        with patch.object(coral.subprocess,'Popen') as process:
            self.assertIsNone(coral.last_video_frame_time(Path('unknown.mkv'),0));process.assert_not_called()

    def test_incomplete_automatic_attempt_yields_and_exact_revision_cooldown_allows_next_video(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/'camera-library';catalog=Path(directory)/'catalog.sqlite'
            with closing(sqlite3.connect(catalog)) as db,db:
                db.execute('CREATE TABLE files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))')
                for index in (1,2):
                    identity=str(index)*64;name='motion-test.mkv';relative=Path('cm5/videos/2026-10-25')/(identity[:16]+'-'+name)
                    path=root/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'unchanged source')
                    os.utime(path,(time.time()-60,time.time()-60))
                    db.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)',('cm5',identity,name,'videos',path.stat().st_size,10,100-index,relative.as_posix(),hashlib.sha256(path.read_bytes()).hexdigest()))
            retries={}
            with patch.object(coral.coral_media_proxy,'video',return_value=None),patch.object(coral,'analyze_video',return_value=dict(complete=False,frames=[],labels=[])) as analyze:
                self.assertIsNone(coral.analyze_next_library_media(FakeAnalyzer(),root,catalog,order='newest',retry_at=retries))
                analyze.assert_called_once()
            self.assertEqual(len(retries),1)
            with closing(sqlite3.connect(catalog)) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM media_analysis').fetchone()[0],0)
            with patch.object(coral.coral_media_proxy,'video',return_value=None),patch.object(coral,'analyze_video',return_value=dict(complete=True,frames=[],labels=[])) as analyze:
                result=coral.analyze_next_library_media(FakeAnalyzer(),root,catalog,order='newest',retry_at=retries)
                self.assertEqual(result['id'],'2'*64);analyze.assert_called_once()
            paused=[False]
            def interrupt(*args,**kwargs):
                paused[0]=True
                return dict(complete=False,interrupted=True,frames=[],labels=[])
            with patch.object(coral.coral_media_proxy,'video',return_value=None),patch.object(coral,'analyze_video',side_effect=interrupt) as analyze:
                self.assertIsNone(coral.analyze_next_library_media(FakeAnalyzer(),root,catalog,order='newest',should_pause=lambda:paused[0]))
                analyze.assert_called_once()

    def test_analyzed_image_is_attached_to_catalog_id_without_mutating_source(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            library = base / "camera-library"
            catalog = base / "catalog.sqlite"
            media_id = "a" * 64
            relative = Path("camera-cm5/photos/2026-09-30") / (media_id[:16] + "-event-000123.jpg")
            source = library / relative
            source.parent.mkdir(parents=True)
            source.write_bytes(b"immutable camera photo")
            old_time = coral.time.time() - 30
            os.utime(source, (old_time, old_time))
            before_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            before_stat = source.stat()
            db = sqlite3.connect(catalog)
            db.execute("CREATE TABLE files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))")
            db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)", (
                "camera-cm5", media_id, "event-000123.jpg", "photos",
                source.stat().st_size, 1727700000000000000, 1727700000.0,
                relative.as_posix(), before_hash,
            ))
            db.commit()
            db.close()

            analyzer = FakeAnalyzer()
            processed = coral.analyze_next_library_media(analyzer, library, catalog)

            self.assertEqual(processed["id"], media_id)
            self.assertEqual(processed["labels"], ["person"])
            self.assertEqual(analyzer.paths, [source])
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before_hash)
            self.assertEqual(source.stat().st_mtime_ns, before_stat.st_mtime_ns)
            self.assertFalse(source.with_suffix(".analysis.json").exists())

            db = sqlite3.connect(catalog)
            record = db.execute("SELECT source_sha,source_bytes,source_mtime,payload FROM media_analysis WHERE camera=? AND id=?",
                                ("camera-cm5", media_id)).fetchone()
            db.close()
            self.assertIsNotNone(record)
            payload = json.loads(record[3])
            self.assertEqual((record[0], record[1], record[2]),
                             (before_hash, source.stat().st_size, 1727700000000000000))
            self.assertEqual(payload["mediaId"], media_id)
            self.assertEqual(payload["sourceSha256"], before_hash)
            self.assertEqual(payload["detections"][0]["label"], "person")

    def test_catalog_path_rejects_traversal(self):
        row = {"camera": "camera-cm5", "id": "a" * 64, "kind": "photos",
               "name": "event-000123.jpg", "bytes": 100,
               "path": "camera-cm5/photos/2026-09-30/../../etc/passwd"}
        self.assertIsNone(coral.catalog_media_path(Path("/unused"), row))

    def test_video_preparation_wait_does_not_block_ready_photo_or_fake_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/'camera-library';catalog=Path(directory)/'catalog.sqlite'
            db=sqlite3.connect(catalog)
            db.execute('CREATE TABLE files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))')
            paths=[]
            for index,kind in enumerate(('videos','videos','videos','photos')):
                identity=hex(index+1)[2:]*64;name='event-test.jpg' if kind=='photos' else 'motion-test.mkv'
                relative=Path('cm5')/kind/'2026-10-23'/(identity[:16]+'-'+name)
                source=root/relative;source.parent.mkdir(parents=True,exist_ok=True);source.write_bytes(b'unchanged original media')
                os.utime(source,(time.time()-60,time.time()-60));paths.append(source)
                db.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)',('cm5',identity,name,kind,source.stat().st_size,10,100-index,relative.as_posix(),hashlib.sha256(source.read_bytes()).hexdigest()))
            db.commit();db.close()
            before=[p.read_bytes() for p in paths]
            with patch.object(coral.coral_media_proxy,'video',side_effect=coral.coral_media_proxy.Pending('preparing')) as proxy:
                result=coral.analyze_next_library_media(FakeAnalyzer(),root,catalog,order='newest')
            self.assertEqual(result['kind'],'photos');self.assertEqual(proxy.call_count,2)
            db=sqlite3.connect(catalog)
            try:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM media_analysis').fetchone()[0],1)
            finally:
                db.close()
            self.assertEqual([p.read_bytes() for p in paths],before)

    def test_video_analysis_records_sparse_timed_detections_and_leaves_video_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "sample.mkv"
            video.write_bytes(b"not rewritten")
            original = video.read_bytes()
            jpeg = b"\xff\xd8" + b"x" * 1200 + b"\xff\xd9"
            probe = SimpleNamespace(stdout="24", stderr=b"")
            frame = SimpleNamespace(stdout=jpeg, stderr=b"")
            analyzer = FakeAnalyzer()
            with patch.object(coral.subprocess, "run", side_effect=[probe, frame, frame, frame, frame]):
                payload = coral.analyze_video(analyzer, video, max_frames=4)
            self.assertTrue(payload["complete"])
            self.assertEqual(payload["sampling"]["sampledFrames"], 4)
            self.assertEqual([item["offsetSeconds"] for item in payload["frames"]], [3.0, 9.0, 15.0, 21.0])
            self.assertEqual(payload["labels"], ["car"])
            self.assertEqual(analyzer.frames, 4)
            self.assertEqual(video.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
