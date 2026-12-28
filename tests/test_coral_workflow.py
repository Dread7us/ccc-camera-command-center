import json
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
import unittest
from datetime import datetime
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
APP = PROJECT / "deploy/pi4/app"
sys.path.insert(0, str(APP))
import coral_workflow


class CoralWorkflowSettingsTests(unittest.TestCase):
    def test_settings_are_bounded_and_round_trip_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "coral-workflow.json"
            values = dict(coral_workflow.DEFAULT_SETTINGS)
            values.update({"enabled": False, "quietMinutes": 25,
                           "maxCpuPercent": 48, "scheduleEnabled": True,
                           "days": [0, 2, 2, 6], "startTime": "23:15",
                           "endTime": "05:30", "backfillOrder": "newest",
                           "videoSampleLimit": 4})
            saved = coral_workflow.save_settings(values, path)
            self.assertEqual(saved["days"], [0, 2, 6])
            self.assertEqual(coral_workflow.load_settings(path), saved)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_invalid_fields_do_not_expand_the_worker_control_surface(self):
        for update in ({"maxCpuPercent": 101}, {"quietMinutes": -1},
                       {"videoSampleLimit": 65}, {"days": [7]},
                       {"startTime": "25:00"}, {"backfillOrder": "random"},
                       {"assignTo": "camera-cm5"}):
            values = dict(coral_workflow.DEFAULT_SETTINGS)
            values.update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                coral_workflow.validate_settings(values)

    def test_overnight_window_uses_the_selected_start_day(self):
        settings = dict(coral_workflow.DEFAULT_SETTINGS)
        settings.update({"scheduleEnabled": True, "days": [0],
                         "startTime": "22:00", "endTime": "06:00"})
        self.assertTrue(coral_workflow.schedule_allows(settings, datetime(2026, 10, 5, 23, 0)))
        self.assertTrue(coral_workflow.schedule_allows(settings, datetime(2026, 10, 6, 4, 0)))
        self.assertFalse(coral_workflow.schedule_allows(settings, datetime(2026, 10, 6, 23, 0)))
        self.assertFalse(coral_workflow.schedule_allows(settings, datetime(2026, 10, 5, 7, 0)))

    def test_cpu_and_motion_gates_only_hold_archive_backfill(self):
        settings = dict(coral_workflow.DEFAULT_SETTINGS)
        settings.update({"maxCpuPercent": 50, "quietMinutes": 10})
        now = datetime(2026, 10, 3, 12, 0)
        recent = now.timestamp() - 60
        policy = coral_workflow.evaluate_policy(settings, now=now, cpu_percent=25,
                                                 last_motion_epoch=recent)
        self.assertFalse(policy["allowed"])
        self.assertIn("motion", policy["reason"])
        policy = coral_workflow.evaluate_policy(settings, now=now, cpu_percent=75,
                                                 last_motion_epoch=now.timestamp() - 900)
        self.assertFalse(policy["allowed"])
        self.assertIn("CPU", policy["reason"])
        policy = coral_workflow.evaluate_policy(settings, now=now, cpu_percent=20,
                                                 last_motion_epoch=now.timestamp() - 900)
        self.assertTrue(policy["allowed"])

    def test_cpu_meter_requires_two_samples_and_uses_proc_stat_deltas(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stat"
            meter = coral_workflow.CpuMeter()
            path.write_text("cpu 100 0 0 900 0 0 0 0\n")
            self.assertIsNone(meter.sample(path, monotonic=3.0))
            path.write_text("cpu 150 0 0 950 0 0 0 0\n")
            self.assertEqual(meter.sample(path, monotonic=5.1), 50.0)


class CoralWorkflowQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "catalog.sqlite"
        self.db = sqlite3.connect(self.db_path)
        self.db.execute("CREATE TABLE files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))")
        self.db.execute("CREATE TABLE media_analysis(camera TEXT,id TEXT,source_sha TEXT,source_bytes INTEGER,source_mtime INTEGER,payload TEXT,updated_epoch REAL,PRIMARY KEY(camera,id))")
        self.rows = [
            ("cm5", "a" * 64, "still-old.jpg", "photos", 100, 10, 1000.0, "x", "1" * 64),
            ("cm5", "b" * 64, "clip-old.mkv", "videos", 200, 20, 2000.0, "x", "2" * 64),
            ("pi4", "c" * 64, "still-new.jpeg", "photos", 300, 30, 3000.0, "x", "3" * 64),
            ("pi4", "d" * 64, "clip-new.mp4", "videos", 400, 40, 4000.0, "x", "4" * 64),
            ("cm5", "e" * 64, "still-old.companion.jpg", "photos", 100, 50, 500.0, "x", "5" * 64),
        ]
        self.db.executemany("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)", self.rows)
        self.db.execute("INSERT INTO media_analysis VALUES(?,?,?,?,?,?,?)", (
            "cm5", "a" * 64, "1" * 64, 100, 10,
            json.dumps({"analysisVersion": 2, "labels": ["person"]}), time.time()))
        # A result for the old source revision must not count as completed.
        self.db.execute("INSERT INTO media_analysis VALUES(?,?,?,?,?,?,?)", (
            "cm5", "b" * 64, "stale", 200, 20,
            json.dumps({"labels": ["car"]}), time.time()))
        self.db.commit()
        self.db.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_counts_only_current_revision_and_returns_oldest_first_by_default(self):
        result = coral_workflow.queue_metrics(self.db_path)
        self.assertTrue(result["available"])
        self.assertEqual((result["total"], result["analyzed"], result["pending"]), (4, 1, 3))
        self.assertEqual(result["percent"], 25.0)
        self.assertEqual(result["byKind"]["photos"], {"total": 2, "analyzed": 1, "pending": 1, "pendingNew": 1, "pendingUpgrade": 0, "annotated": 1})
        self.assertEqual(result["byKind"]["videos"], {"total": 2, "analyzed": 0, "pending": 2, "pendingNew": 2, "pendingUpgrade": 0, "annotated": 0})
        self.assertEqual((result['pendingNew'], result['pendingUpgrade'], result['annotated']), (3, 0, 1))
        self.assertEqual([item["id"] for item in result["items"]], ["b" * 64, "c" * 64, "d" * 64])

    def test_newest_order_is_applied_to_the_live_queue_sample(self):
        result = coral_workflow.queue_metrics(self.db_path, order="newest")
        self.assertEqual([item["id"] for item in result["items"]], ["d" * 64, "c" * 64, "b" * 64])

    def test_legacy_quality_refresh_is_separate_and_new_media_runs_first(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE media_analysis SET payload=? WHERE id=?", (json.dumps({'labels': ['person']}), 'a'*64))
            db.execute("UPDATE files SET epoch=9999 WHERE id=?", ('a'*64,))
        newest = coral_workflow.queue_metrics(self.db_path, order='newest')
        self.assertEqual((newest['analyzed'],newest['pendingNew'],newest['pendingUpgrade'],newest['annotated']), (0,3,1,1))
        self.assertEqual([r['id'] for r in newest['items']], ['d'*64,'c'*64,'b'*64,'a'*64])
        self.assertEqual([r['pendingReason'] for r in newest['items']], ['new','new','new','upgrade'])
        self.assertEqual(newest['items'][-1]['analysisVersion'], 0)
        oldest = coral_workflow.queue_metrics(self.db_path, order='oldest')
        self.assertEqual([r['id'] for r in oldest['items']], ['b'*64,'c'*64,'d'*64,'a'*64])
        with closing(sqlite3.connect(self.db_path)) as db, db:
            self.assertEqual(json.loads(db.execute('SELECT payload FROM media_analysis WHERE id=?',('a'*64,)).fetchone()[0]), {'labels':['person']})

    def test_invalid_or_missing_analysis_version_needs_refresh_and_future_integer_version_is_current(self):
        for version in (None,0,-1,'2','not-a-version',2.0,True):
            with self.subTest(version=version), closing(sqlite3.connect(self.db_path)) as db, db:
                db.execute('UPDATE media_analysis SET payload=? WHERE id=?',(json.dumps({'analysisVersion':version}),'a'*64))
            result=coral_workflow.queue_metrics(self.db_path)
            self.assertEqual(result['pendingUpgrade'],1)
            self.assertEqual(result['analyzed'],0)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('UPDATE media_analysis SET payload=? WHERE id=?',(json.dumps({'analysisVersion':3}),'a'*64))
        result=coral_workflow.queue_metrics(self.db_path)
        self.assertEqual(result['pendingUpgrade'],0)
        self.assertEqual(result['analyzed'],1)

    def test_null_source_revision_is_new_work_not_a_quality_upgrade(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('UPDATE media_analysis SET source_sha=NULL WHERE id=?',('a'*64,))
        result=coral_workflow.queue_metrics(self.db_path)
        self.assertEqual((result['analyzed'],result['pendingNew'],result['pendingUpgrade']), (0,4,0))

    def test_missing_catalog_is_reported_without_fabricating_empty_success(self):
        result = coral_workflow.queue_metrics(Path(self.temp.name) / "missing.sqlite")
        self.assertFalse(result["available"])
        self.assertIn("unavailable", result["error"].lower())

    def test_status_requires_a_fresh_worker_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "status.json"
            settings_path = Path(directory) / "settings.json"
            settings_path.write_text(json.dumps(coral_workflow.DEFAULT_SETTINGS))
            status_path.write_text(json.dumps({"available": True,
                                               "updatedEpoch": time.time() - 60,
                                               "library": {"busy": True}, "worker": {}}))
            status = coral_workflow.status_payload(config_path=settings_path,
                catalog_path=self.db_path, status_path=status_path)
            self.assertFalse(status["worker"]["available"])
            self.assertFalse(status["worker"]["busy"])
            self.assertTrue(status["worker"]["reportedBusy"])
            self.assertTrue(status["worker"]["stalled"])
            self.assertIn("stale", status["worker"]["error"].lower())
            self.assertGreaterEqual(status["worker"]["statusAgeSeconds"], 60)
            self.assertFalse(status['policy']['allowed'])
            self.assertIn('stale', status['policy']['reason'].lower())


if __name__ == "__main__":
    unittest.main()
