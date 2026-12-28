import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path


import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "deploy/pi4/app"))
import archive_retention


class ArchiveRetentionPolicyTests(unittest.TestCase):
    def test_default_policy_is_inactive_and_custom_days_are_bounded(self):
        self.assertFalse(archive_retention.DEFAULT_SETTINGS["enabled"])
        for days in (1, 7, 90, 365, 3650):
            value = dict(archive_retention.DEFAULT_SETTINGS, retentionDays=days)
            self.assertEqual(archive_retention.validate_settings(value)["retentionDays"], days)
        for update in ({"retentionDays": 0}, {"retentionDays": 3651},
                       {"retentionDays": True}, {"enabled": 1},
                       {"runTime": "24:00"}, {"unexpected": True}):
            value = dict(archive_retention.DEFAULT_SETTINGS, **update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                archive_retention.validate_settings(value)

    def test_policy_round_trips_atomically_and_preserves_default_off(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive-retention.json"
            values = {"enabled": True, "retentionDays": 90, "runTime": "02:15"}
            self.assertEqual(archive_retention.save_settings(values, path), values)
            self.assertEqual(archive_retention.load_settings(path), values)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(archive_retention.load_settings(path.with_name("missing.json")),
                             archive_retention.DEFAULT_SETTINGS)

    def test_daily_schedule_catches_up_once_and_only_when_enabled(self):
        settings = {"enabled": True, "retentionDays": 7, "runTime": "03:30"}
        self.assertTrue(archive_retention.run_is_due(
            settings, now=datetime(2026, 10, 8, 4, 0), last_run_date="2026-10-07"))
        self.assertFalse(archive_retention.run_is_due(
            settings, now=datetime(2026, 10, 8, 3, 29), last_run_date="2026-10-07"))
        self.assertFalse(archive_retention.run_is_due(
            settings, now=datetime(2026, 10, 8, 4, 0), last_run_date="2026-10-08"))
        settings["enabled"] = False
        self.assertFalse(archive_retention.run_is_due(
            settings, now=datetime(2026, 10, 8, 4, 0), last_run_date="2026-10-07"))

    def test_preview_counts_only_records_older_than_cutoff_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.sqlite"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE files(camera TEXT,id TEXT,bytes INTEGER,epoch REAL)")
            db.executemany("INSERT INTO files VALUES(?,?,?,?)", [
                ("cm5", "old", 100, 999),
                ("pi4", "boundary", 200, 1000 + 7 * 86400),
                ("pi3", "new", 300, 1001 + 7 * 86400),
            ])
            db.commit()
            db.close()
            result = archive_retention.preview(path, 7, now_epoch=1000 + 7 * 86400)
            self.assertTrue(result["available"])
            self.assertEqual((result["items"], result["bytes"]), (1, 100))
            db = sqlite3.connect(path)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 3)
            db.close()


if __name__ == "__main__":
    unittest.main()
