"""Exercise space recovery using disposable native CCC catalogs and media."""

import importlib.util
import json
import math
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0,str(HERE))
import test_library_lifecycle as fixtures

SPEC = importlib.util.spec_from_file_location('reviewed_space_recovery', ROOT / 'deploy/pi4/app/library_space_recovery.py')
RECOVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECOVERY)


class SpaceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.LifecycleTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.ns['library_lifecycle'] = self.fixture.engine
        self.recovery = RECOVERY.Recovery(self.fixture.ns)
        with self.fixture.engine.db():
            pass
        self.capacity = patch.object(self.recovery, 'capacity', return_value=(0, 1024**4))
        self.capacity_mock = self.capacity.start()
        self.addCleanup(self.capacity.stop)

    @staticmethod
    def request(action='delete_local', **changes):
        return dict(action=action, camera='*', kind='both', beforeEpoch=None, targetGiB=None,
                    destination='google-drive-backup' if action == 'cloud_offload' else '') | changes

    def confirm(self, plan, *, cloud=False):
        return self.recovery.start(dict(planId=plan['planId'], confirmed=True,
                                        confirmation='' if cloud else 'DELETE LOCAL', cloudOnlyConfirmed=cloud))

    def row(self, name, *, age=20, content=b'original media', camera='cm5', kind='videos'):
        return self.fixture.row(name=name, age=age, content=content, camera=camera, kind=kind)

    def assert_exists(self, row):
        self.assertTrue((self.fixture.root / row['path']).is_file())

    def test_preview_only_freezes_matching_local_unprotected_revisions(self):
        selected = self.row('oldest.mkv', age=40)
        protected = self.row('protected.mkv', age=38)
        newer = self.row('newer.mkv', age=1)
        other = self.row('other-camera.mkv', age=45, camera='pi3')
        photo = self.row('old-photo.jpg', age=45, kind='photos')
        missing = self.row('missing.mkv', age=50)
        (self.fixture.root / missing['path']).unlink()
        self.fixture.engine.protect([fixtures.lifecycle.item_key(protected)], True)

        preview = self.recovery.preview(self.request(camera='cm5', kind='videos', beforeEpoch=time.time() - 7 * 86400))

        self.assertEqual(preview['count'], 1)
        self.assertEqual(preview['items'][0]['name'], selected['name'])
        for row in (selected, protected, newer, other, photo):
            self.assert_exists(row)
        with self.recovery.db() as db:
            self.assertEqual(db.execute('SELECT state FROM library_space_plans WHERE id=?', (preview['planId'],)).fetchone()[0], 'draft')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM library_item_deletions').fetchone()[0], 0)

    def test_exact_confirmation_and_later_arrivals_are_held_out_of_deletion(self):
        reviewed = self.row('reviewed.mkv')
        preview = self.recovery.preview(self.request(kind='videos'))
        later = self.row('later.mkv', age=30)
        with self.assertRaisesRegex(ValueError, 'Type DELETE LOCAL'):
            self.recovery.start(dict(planId=preview['planId'], confirmed=True, confirmation='DELETE', cloudOnlyConfirmed=False))
        self.confirm(preview)
        self.assertTrue(self.recovery.delete_next())
        self.assertTrue(self.recovery.delete_next())
        self.assertFalse((self.fixture.root / reviewed['path']).exists())
        self.assert_exists(later)
        status = self.recovery.status(preview['planId'])
        self.assertEqual((status['state'], status['completed'], status['freedBytes']), ('complete', 1, reviewed['bytes']))
        with self.fixture.engine.db() as db:
            suppressed = db.execute('SELECT sha,bytes FROM library_item_deletions WHERE camera=? AND id=?',
                                    (reviewed['camera'], reviewed['id'])).fetchone()
        self.assertEqual(tuple(suppressed), (reviewed['sha'], reviewed['bytes']))

    def test_protection_after_review_refuses_local_delete(self):
        row = self.row('protect-after-review.mkv')
        preview = self.recovery.preview(self.request())
        self.fixture.engine.protect([fixtures.lifecycle.item_key(row)], True)
        self.confirm(preview)
        self.assertTrue(self.recovery.delete_next())
        self.assert_exists(row)
        status = self.recovery.status(preview['planId'])
        self.assertEqual(status['state'], 'failed')
        self.assertIn('Protected', status['error'])

    def test_source_revision_change_after_review_refuses_local_delete(self):
        row = self.row('changed-after-review.mkv')
        preview = self.recovery.preview(self.request())
        with self.fixture.engine.db() as db:
            db.execute('UPDATE files SET mtime=mtime+1 WHERE id=?', (row['id'],))
        self.confirm(preview)
        self.assertTrue(self.recovery.delete_next())
        self.assert_exists(row)
        self.assertEqual(self.recovery.status(preview['planId'])['state'], 'failed')

    def test_repeated_start_and_recreated_worker_resume_once_without_double_delete(self):
        first = self.row('first.mkv', age=21)
        second = self.row('second.mkv', age=20)
        preview = self.recovery.preview(self.request())
        self.confirm(preview)
        self.recovery.delete_next()
        repeated = self.confirm(preview)
        self.assertEqual(repeated['jobId'], preview['planId'])
        resumed = RECOVERY.Recovery(self.fixture.ns)
        resumed.capacity = self.recovery.capacity
        resumed.delete_next()
        resumed.delete_next()
        self.assertFalse((self.fixture.root / first['path']).exists())
        self.assertFalse((self.fixture.root / second['path']).exists())
        status = resumed.status(preview['planId'])
        self.assertEqual((status['state'], status['completed'], status['freedBytes']),
                         ('complete', 2, first['bytes'] + second['bytes']))

    def test_restart_between_native_delete_and_progress_commit_uses_existing_tombstone(self):
        reviewed = self.row('interrupted.mkv')
        preview = self.recovery.preview(self.request())
        unselected = self.row('arrived-later.mkv', age=40)
        self.confirm(preview)
        native_delete = RECOVERY.library_items.delete_selected

        def process_stopped(ns, payload):
            native_delete(ns, payload)
            raise SystemExit('Synthetic interruption after native durable deletion')

        with patch.object(RECOVERY.library_items, 'delete_selected', side_effect=process_stopped):
            with self.assertRaises(SystemExit):
                self.recovery.delete_next()
        self.assertFalse((self.fixture.root / reviewed['path']).exists())
        resumed = RECOVERY.Recovery(self.fixture.ns)
        resumed.capacity = self.recovery.capacity
        self.assertTrue(resumed.delete_next())
        self.assertTrue(resumed.delete_next())
        status = resumed.status(preview['planId'])
        self.assertEqual((status['state'], status['completed'], status['freedBytes']),
                         ('complete', 1, reviewed['bytes']))
        with resumed.db() as db:
            marker = db.execute('SELECT pending_bytes FROM library_space_plans WHERE id=?',
                                (preview['planId'],)).fetchone()[0]
        self.assertEqual(marker, 0)
        self.assert_exists(unselected)

    def test_crash_credit_matches_native_shared_jpeg_metadata_family(self):
        reviewed = self.row('shared.jpg', kind='photos')
        metadata = self.row('shared.json', kind='photos', content=b'{"info":"saved"}')
        preview = self.recovery.preview(self.request())
        sibling = self.row('shared.jpeg', kind='photos', content=b'later sibling photo')
        self.confirm(preview)
        native_delete = RECOVERY.library_items.delete_selected

        def process_stopped(ns, payload):
            native_delete(ns, payload)
            raise SystemExit('Synthetic interruption after native deletion and sidecar cleanup')

        with patch.object(RECOVERY.library_items, 'delete_selected', side_effect=process_stopped):
            with self.assertRaises(SystemExit):
                self.recovery.delete_next()
        resumed = RECOVERY.Recovery(self.fixture.ns)
        resumed.capacity = self.recovery.capacity
        resumed.delete_next()
        resumed.delete_next()
        self.assertEqual(resumed.status(preview['planId'])['freedBytes'], reviewed['bytes'] + metadata['bytes'])
        self.assert_exists(sibling)

    def test_other_workflow_skip_clears_previous_pending_credit(self):
        moved = self.row('moved-by-cloud.mkv', age=40)
        separately_deleted = self.row('deleted-by-owner.mkv', age=30)
        preview = self.recovery.preview(self.request())
        self.confirm(preview)
        with self.recovery.db() as db:
            db.execute('UPDATE library_space_plans SET pending_bytes=? WHERE id=?', (moved['bytes'], preview['planId']))
        with self.fixture.engine.db() as db:
            db.execute('DELETE FROM files WHERE camera=? AND id=?', (moved['camera'], moved['id']))
        (self.fixture.root / moved['path']).unlink()
        RECOVERY.library_items.delete_selected(self.fixture.ns,
            dict(confirmed=True, items=[fixtures.lifecycle.item_key(separately_deleted)]))

        self.recovery.delete_next()
        with self.recovery.db() as db:
            pending = db.execute('SELECT pending_bytes FROM library_space_plans WHERE id=?',
                                 (preview['planId'],)).fetchone()[0]
        self.assertEqual(pending, 0)
        self.recovery.delete_next()
        self.recovery.delete_next()
        self.assertEqual(self.recovery.status(preview['planId'])['freedBytes'], 0)

    def test_target_selection_uses_oldest_first_and_stops_at_requested_space(self):
        first = self.row('oldest.mkv', age=40, content=b'a')
        second = self.row('newer.mkv', age=30, content=b'b')
        self.capacity_mock.return_value = (1024**3 - 1, 2 * 1024**3)
        preview = self.recovery.preview(self.request(targetGiB=1))
        self.assertEqual(preview['count'], 1)
        self.assertEqual(preview['items'][0]['name'], first['name'])
        self.assert_exists(second)

    def test_invalid_numeric_scope_refuses_before_plan_creation(self):
        for changes in ({'targetGiB': float('nan')}, {'beforeEpoch': float('inf')},
                        {'targetGiB': True}, {'beforeEpoch': -1}, {'targetGiB': 0}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.recovery.preview(self.request(**changes))

    def test_cloud_confirmation_uses_native_once_approval_and_preserves_recurring_config(self):
        row = self.row('cloud-exact.mkv')
        with self.fixture.engine.db() as db:
            fixtures.lifecycle.put(db, 'destinations', [dict(id='google-drive-backup', name='Drive', remote='demo', folder='Camera-Library')])
        recurring_before = self.fixture.engine.settings()
        with patch.object(fixtures.archive, 'destination', side_effect=lambda value: value):
            preview = self.recovery.preview(self.request('cloud_offload'))
            with self.fixture.engine.db() as db:
                before = db.execute('SELECT items,config,state FROM lifecycle_plans WHERE id=?', (preview['planId'],)).fetchone()
            with self.assertRaisesRegex(ValueError, 'Confirm replacing'):
                self.recovery.start(dict(planId=preview['planId'], confirmed=True, confirmation='', cloudOnlyConfirmed=False))
            self.confirm(preview, cloud=True)
            with self.fixture.engine.db() as db:
                after = db.execute('SELECT items,config,mode,state FROM lifecycle_plans WHERE id=?', (preview['planId'],)).fetchone()
            self.assertEqual(after['items'], before['items'])
            self.assertEqual(after['config'], before['config'])
            self.assertEqual((after['mode'], after['state']), ('once', 'waiting'))
            self.assertEqual(self.fixture.engine.settings(), recurring_before)
        self.assert_exists(row)

    def cloud_preview(self):
        row = self.row('cloud-reviewed.mkv')
        with self.fixture.engine.db() as db:
            fixtures.lifecycle.put(db, 'destinations', [dict(id='google-drive-backup', name='Drive', remote='demo', folder='Camera-Library')])
        return row, self.recovery.preview(self.request('cloud_offload'))

    def test_cloud_rejects_native_manifest_changed_after_review(self):
        row, preview = self.cloud_preview()
        with self.fixture.engine.db() as db:
            db.execute('UPDATE lifecycle_plans SET items=? WHERE id=?', ('[]', preview['planId']))
        with self.assertRaisesRegex(ValueError, 'selection changed'):
            self.confirm(preview, cloud=True)
        self.assert_exists(row)

    def test_cloud_rejects_cancelled_preapproved_native_batch(self):
        row, preview = self.cloud_preview()
        with self.fixture.engine.db() as db:
            db.execute("UPDATE lifecycle_plans SET mode='once',state='cancelled' WHERE id=?", (preview['planId'],))
        with self.assertRaisesRegex(ValueError, 'stopped'):
            self.confirm(preview, cloud=True)
        self.assert_exists(row)

    def test_headroom_deferral_refunds_daily_allowance_and_keeps_source(self):
        path = ROOT / 'deploy/pi4/app/library_lifecycle.py'
        spec = importlib.util.spec_from_file_location('reviewed_headroom_lifecycle', path)
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
        engine = runtime.Lifecycle(self.fixture.ns)
        row = self.row('headroom.mkv')
        config = fixtures.config(action='archive', format='zip')
        plan = engine.plan(config)
        engine.approve(plan['id'], True, once=True)
        with patch.object(runtime.shutil, 'disk_usage', return_value=SimpleNamespace(free=0, total=100)):
            self.assertFalse(engine.tick())
        with engine.db() as db:
            key = 'budget-' + fixtures.policy.local_now(config).date().isoformat()
            used = runtime.get(db, key, None)
            outcome = db.execute('SELECT state,attempts,message FROM lifecycle_results WHERE plan=?', (plan['id'],)).fetchone()
        self.assertEqual(used, dict(items=0, bytes=0))
        self.assertEqual((outcome['state'], outcome['attempts']), ('waiting', 0))
        self.assertIn('archive working space', outcome['message'])
        self.assert_exists(row)

    def test_cancelled_cloud_preview_is_hidden_and_never_approved(self):
        row, preview = self.cloud_preview()
        self.assertTrue(self.recovery.cancel_review(dict(planId=preview['planId']))['cancelled'])
        self.assertTrue(self.recovery.cancel_review(dict(planId=preview['planId']))['cancelled'])
        with self.fixture.engine.db() as db:
            native = db.execute('SELECT state,mode FROM lifecycle_plans WHERE id=?',(preview['planId'],)).fetchone()
            hidden = db.execute('SELECT 1 FROM lifecycle_hidden_plans WHERE plan=?',(preview['planId'],)).fetchone()
        self.assertEqual((native['state'],native['mode']),('cancelled','review'))
        self.assertIsNotNone(hidden)
        self.assertEqual(self.recovery.status(preview['planId'])['state'],'cancelled')
        self.assert_exists(row)

    def test_cancel_preview_cannot_stop_a_confirmed_deletion(self):
        row = self.row('confirmed.mkv')
        preview = self.recovery.preview(self.request())
        self.confirm(preview)
        with self.assertRaisesRegex(ValueError,'already started'):
            self.recovery.cancel_review(dict(planId=preview['planId']))
        self.assertEqual(self.recovery.status(preview['planId'])['state'],'queued')
        self.assert_exists(row)


if __name__ == '__main__':
    unittest.main()
