"""Automatic space guard regressions; all media and databases are disposable.

Cloud destinations, disk capacity and worker execution are mocked. These tests
never contact an enrolled appliance or upload/delete user recordings.
"""
import copy
import json
import os
import time
import unittest
from unittest.mock import patch

import test_library_lifecycle as fixtures
import library_items
import library_lifecycle as lifecycle
import library_space_guard as space_guard


GiB = 1024 ** 3


class SpaceGuardTests(unittest.TestCase):
    row = fixtures.LifecycleTests.row

    def setUp(self):
        fixtures.LifecycleTests.setUp(self)
        self.ns['library_lifecycle'] = self.engine
        self.guard = space_guard.SpaceGuard(self.ns)
        self.ns['library_space_guard'] = self.guard
        self.free, self.total = 60 * GiB, 192 * GiB
        capacity = patch.object(space_guard.SpaceGuard, 'capacity', side_effect=lambda: (self.free, self.total))
        capacity.start()
        self.addCleanup(capacity.stop)
        self.destinations = [dict(id='google-drive-backup', name='Google Drive backup',
                                 remote='fixture-drive', folder='camera-backup')]
        self.save_destinations()
        destinations = patch.object(self.engine, 'destinations', side_effect=lambda: copy.deepcopy(self.destinations))
        destinations.start()
        self.addCleanup(destinations.stop)
        connections = patch.object(self.engine, 'validate_connections')
        self.connections = connections.start()
        self.addCleanup(connections.stop)
        cloud = patch.object(space_guard.archive, 'destination', side_effect=lambda value: dict(value))
        self.cloud = cloud.start()
        self.addCleanup(cloud.stop)

    def save_destinations(self):
        with self.engine.db() as db:
            lifecycle.put(db, 'destinations', self.destinations)

    def quiet_row(self, name='recording.mkv', age=20, quiet_seconds=600, nanoseconds=False, **kwargs):
        row = self.row(name=name, age=age, **kwargs)
        target = self.root / row['path']
        stamp = int((time.time() - quiet_seconds) * 1_000_000_000)
        os.utime(target, ns=(stamp, stamp))
        row['mtime'] = target.stat().st_mtime_ns if nanoseconds else int(target.stat().st_mtime)
        with self.engine.db() as db:
            db.execute('UPDATE files SET mtime=? WHERE camera=? AND id=?',
                       (row['mtime'], row['camera'], row['id']))
        return row

    def runtime(self):
        with self.engine.db() as db:
            return lifecycle.get(db, space_guard.RUNTIME_KEY, {})

    def plans(self, active_only=False):
        with self.engine.db() as db:
            sql = "SELECT * FROM lifecycle_plans WHERE mode='space_guard'"
            if active_only:
                sql += " AND state IN ('waiting','running')"
            return [dict(row) for row in db.execute(sql + ' ORDER BY created,id')]

    def prepare(self):
        self.guard.prepare(force=True)
        plans = self.plans(active_only=True)
        self.assertEqual(len(plans), 1)
        return plans[0], json.loads(plans[0]['items'])

    def test_invalid_settings_never_change_saved_settings_or_prepare_media(self):
        row = self.quiet_row()
        baseline = self.guard.settings()
        valid = dict(enabled=True, minimumFreeGiB=50, destination='google-drive-backup')
        invalid = [None, [], {}, dict(valid, extra=True),
                   dict(valid, enabled=1), dict(valid, enabled='true'),
                   dict(valid, minimumFreeGiB=True), dict(valid, minimumFreeGiB=-1),
                   dict(valid, minimumFreeGiB=0), dict(valid, minimumFreeGiB=float('nan')),
                   dict(valid, minimumFreeGiB=float('inf')), dict(valid, destination=[]),
                   dict(valid, destination='unconfigured-destination')]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.guard.save(value)
                self.assertEqual(self.guard.settings(), baseline)
                self.assertFalse(self.plans())
                self.assertTrue((self.root / row['path']).exists())

    def test_defaults_and_read_only_status_never_prepare_work(self):
        row = self.quiet_row()
        self.assertEqual(self.guard.settings(), dict(enabled=True, minimumFreeGiB=50,
                                                    destination='google-drive-backup'))
        status = self.guard.status()
        self.assertEqual((status['minimumBytes'], status['triggerBytes'], status['targetBytes']),
                         (50 * GiB, 75 * GiB, 100 * GiB))
        self.assertEqual((status['freeBytes'], status['totalBytes']), (self.free, self.total))
        self.assertIsNone(status['job'])
        self.assertFalse(self.plans())
        self.assertTrue((self.root / row['path']).exists())

    def test_large_dvr_starts_early_and_pauses_only_continuous_before_reserve(self):
        self.total = 906 * GiB
        self.free = 150 * GiB
        self.quiet_row()
        self.guard.prepare(force=True)
        self.assertFalse(self.plans())
        self.free -= 1
        plan, _ = self.prepare()
        status = self.guard.status()
        self.assertEqual([status[k] for k in ('minimumBytes', 'continuousPauseBytes',
            'continuousResumeBytes', 'triggerBytes', 'targetBytes')],
            [i * GiB for i in (50, 75, 100, 150, 175)])
        self.free = 75 * GiB
        self.assertIn('paused', self.guard.continuous_hold(False))
        self.free = 90 * GiB
        self.assertTrue(self.guard.continuous_hold(True))
        self.assertFalse(self.guard.continuous_hold(False))
        self.free = 100 * GiB
        self.assertFalse(self.guard.continuous_hold(True))
        self.free = 175 * GiB
        with self.engine.db() as db:
            self.assertFalse(self.guard.allowed(db, plan['id']))

    def test_recording_hold_respects_switch_and_missing_drive(self):
        with patch.object(self.guard, 'capacity', side_effect=OSError('offline')):
            self.assertIn('paused', self.guard.continuous_hold(False))
        self.guard.save(dict(enabled=False, minimumFreeGiB=50, destination='google-drive-backup'))
        self.assertFalse(self.guard.continuous_hold(True))
        self.ns['CFG']['central'] = False
        self.assertFalse(self.guard.continuous_hold(False))

    def test_no_work_at_trigger_and_one_immediate_native_plan_below_trigger(self):
        row = self.quiet_row()
        self.free = 75 * GiB
        self.guard.prepare(force=True)
        self.assertFalse(self.plans())
        self.free -= 1
        before = time.time()
        plan, items = self.prepare()
        self.assertEqual([item['row'] for item in items], [row])
        self.assertEqual(plan['state'], 'waiting')
        self.assertLessEqual(plan['not_before'], time.time())
        self.assertGreaterEqual(plan['not_before'], before)
        self.assertEqual(items[0]['rule']['action'], 'cloud_offload')
        self.assertEqual(items[0]['rule']['format'], 'zip')
        self.assertTrue(self.guard.is_plan(plan['id']))
        with self.engine.db() as db:
            self.assertTrue(self.guard.allowed(db, plan['id']))
        self.assertTrue((self.root / row['path']).exists())

    def test_hysteresis_keeps_active_until_target_then_stops_until_trigger(self):
        self.quiet_row()
        plan, _ = self.prepare()
        self.free = 90 * GiB
        self.guard.prepare(force=True)
        self.assertEqual(self.plans(active_only=True)[0]['id'], plan['id'])
        self.assertTrue(self.runtime()['active'])
        self.free = 100 * GiB
        with self.engine.db() as db:
            self.assertFalse(self.guard.allowed(db, plan['id']))
        self.guard.prepare(force=True)
        self.assertFalse(self.runtime()['active'])
        self.assertEqual(self.plans()[0]['state'], 'cancelled')
        self.free = 90 * GiB
        self.guard.prepare(force=True)
        self.assertEqual(len(self.plans()), 1)

    def test_restart_reclaims_existing_job_without_duplicate_or_approval(self):
        row = self.quiet_row()
        plan, items = self.prepare()
        restarted = space_guard.SpaceGuard(self.ns)
        restarted.prepare(force=True)
        self.assertEqual([p['id'] for p in self.plans()], [plan['id']])
        self.assertIn(restarted.identity(row), restarted.claims)
        self.assertEqual(restarted.status()['job']['id'], plan['id'])
        with self.engine.db() as db:
            self.assertTrue(restarted.allowed(db, plan['id']))
        self.assertEqual(items[0]['row'], row)

    def test_selection_is_oldest_first_and_excludes_protected_recent_missing_or_partial(self):
        newer = self.quiet_row(name='newer.jpg', age=10, kind='photos')
        oldest = self.quiet_row(name='oldest.mkv', age=30)
        protected = self.quiet_row(name='protected.mkv', age=50)
        recent = self.quiet_row(name='recent.mkv', age=0)
        hot = self.quiet_row(name='hot.mkv', quiet_seconds=1)
        partial = self.quiet_row(name='recording.mkv.part', age=50)
        missing = self.quiet_row(name='missing.mkv', age=50)
        (self.root / missing['path']).unlink()
        self.engine.protect([protected], True)
        _, items = self.prepare()
        self.assertEqual([i['row']['id'] for i in items], [oldest['id'], newer['id']])
        for row in (oldest, newer, protected, recent, hot, partial):
            self.assertTrue((self.root / row['path']).exists())

    def test_nanosecond_catalog_timestamps_are_accepted_when_file_is_quiet(self):
        row = self.quiet_row(nanoseconds=True)
        _, items = self.prepare()
        self.assertEqual(items[0]['row'], row)

    def test_recent_physical_write_is_not_selected_even_if_catalog_timestamp_is_old(self):
        row = self.quiet_row()
        os.utime(self.root / row['path'], None)
        self.guard.prepare(force=True)
        self.assertFalse(self.plans())

    def test_selection_bounded_to_256_and_overlapping_pass_does_not_duplicate(self):
        for index in range(258):
            self.quiet_row(name=f'{index:03}.mkv', age=300-index)
        plan, items = self.prepare()
        self.assertEqual(len(items), 256)
        self.assertEqual(items[0]['row']['name'], '000.mkv')
        self.assertEqual(items[-1]['row']['name'], '255.mkv')
        self.guard.prepare(force=True)
        self.assertEqual([p['id'] for p in self.plans()], [plan['id']])

    def test_byte_bound_and_target_shortfall_bound_without_large_test_files(self):
        # Shrink the real bound for this test, retaining the actual selection path.
        self.quiet_row(name='one.mkv', age=30, content=b'1' * 20)
        self.quiet_row(name='two.mkv', age=20, content=b'2' * 20)
        self.quiet_row(name='three.mkv', age=10, content=b'3' * 20)
        with patch.object(space_guard, 'MAX_BYTES', 45):
            _, items = self.prepare()
        self.assertEqual(sum(i['row']['bytes'] for i in items), 40)
        with self.engine.db() as db:
            selected = self.guard._selection(db, time.time(), 15)
        self.assertEqual(len(selected), 1)

    def test_small_volume_uses_fit_buffer_and_rejects_impossible_minimum(self):
        self.total = 64 * GiB
        self.free = 53 * GiB
        status = self.guard.status()
        self.assertGreater(status['triggerBytes'], 50 * GiB)
        self.assertGreater(status['targetBytes'], status['triggerBytes'])
        self.assertLess(status['targetBytes'], self.total)
        with self.assertRaises(ValueError):
            self.guard.save(dict(enabled=True, minimumFreeGiB=63, destination='google-drive-backup'))
        self.total = 32 * GiB
        self.guard.prepare(force=True)
        self.assertEqual(self.guard.status()['state'], 'insufficient-capacity')
        self.assertFalse(self.plans())

    def test_pause_persists_across_restart_and_prevents_existing_plan_authorization(self):
        self.quiet_row()
        plan, _ = self.prepare()
        with self.engine.db() as db:
            self.guard.pause(db)
        restarted = space_guard.SpaceGuard(self.ns)
        restarted.prepare(force=True)
        self.assertFalse(restarted.settings()['enabled'])
        with self.engine.db() as db:
            self.assertFalse(restarted.allowed(db, plan['id']))
        self.assertEqual(len(self.plans()), 1)
        self.assertFalse(restarted.claims)
        self.assertEqual(restarted.status()['state'], 'disabled')

    def test_disable_and_destination_change_cancel_old_job_and_require_new_registration(self):
        self.quiet_row()
        old, _ = self.prepare()
        self.destinations.append(dict(id='second-drive', name='Second Drive', remote='second', folder='backup'))
        self.save_destinations()
        self.guard.save(dict(enabled=True, minimumFreeGiB=50, destination='second-drive'))
        self.assertEqual(self.plans()[0]['state'], 'cancelled')
        with self.engine.db() as db:
            self.assertFalse(self.guard.allowed(db, old['id']))
        new, items = self.prepare()
        self.assertNotEqual(new['id'], old['id'])
        self.assertEqual(items[0]['rule']['destination'], 'second-drive')
        self.guard.save(dict(enabled=False, minimumFreeGiB=50, destination='second-drive'))
        self.guard.prepare(force=True)
        self.assertFalse(self.plans(active_only=True))
        self.assertFalse(self.guard.settings()['enabled'])

    def test_only_registered_current_job_is_authorized_not_mode_spoof(self):
        self.quiet_row()
        plan, _ = self.prepare()
        with self.engine.db() as db:
            columns = list(plan)
            forged = dict(plan, id='unregistered-plan')
            db.execute('INSERT INTO lifecycle_plans (' + ','.join(columns) + ') VALUES (' +
                       ','.join('?' for _ in columns) + ')', tuple(forged[key] for key in columns))
            self.assertFalse(self.guard.allowed(db, forged['id']))
            self.assertFalse(self.engine.allowed(db, forged['id']))
            self.assertTrue(self.guard.allowed(db, plan['id']))
            self.assertTrue(self.engine.allowed(db, plan['id']))
        self.assertFalse(self.guard.is_plan(forged['id']))

    def test_revision_and_late_protection_still_refused_before_native_removal(self):
        row = self.quiet_row()
        plan, _ = self.prepare()
        # The native current() check remains the final source authorization path.
        with self.engine.db() as db:
            db.execute('UPDATE files SET sha=? WHERE id=?', ('changed-source', row['id']))
            with self.assertRaisesRegex(library_items.Refused, 'revision'):
                self.engine.current(db, row, plan['id'])
            db.execute('UPDATE files SET sha=? WHERE id=?', (row['sha'], row['id']))
        self.engine.protect([row], True)
        with self.engine.db() as db:
            with self.assertRaisesRegex(library_items.Refused, 'Protected'):
                self.engine.current(db, row, plan['id'])
        self.assertTrue((self.root / row['path']).exists())

    def test_prepare_throttled_but_force_rechecks_and_status_is_observational(self):
        self.quiet_row()
        self.free = 80 * GiB
        with patch.object(space_guard.time, 'time', return_value=time.time()) as clock:
            self.guard.prepare()
            checked = self.runtime()['checkedEpoch']
            self.free = 60 * GiB
            self.guard.status()
            self.assertEqual(self.runtime()['checkedEpoch'], checked)
            clock.return_value += space_guard.CHECK_SECONDS - 1
            self.guard.prepare()
            self.assertFalse(self.plans())
            self.guard.prepare(force=True)
        self.assertEqual(len(self.plans()), 1)

    def test_destination_authorization_cooldown_and_failed_revision_are_not_busy_retried(self):
        row = self.quiet_row()
        now = time.time()
        with self.engine.db() as db:
            lifecycle.put(db, 'cloud-authorization-retry', {'google-drive-backup': now + 60})
        self.guard.prepare(force=True)
        self.assertFalse(self.plans())
        self.assertEqual(self.guard.status()['state'], 'reconnecting')
        with self.engine.db() as db:
            lifecycle.put(db, 'cloud-authorization-retry', {})
        plan, items = self.prepare()
        self.engine.record(plan['id'], 0, items[0], 'failed', 'Fixture upload failed')
        with self.engine.db() as db:
            db.execute("UPDATE lifecycle_plans SET state='complete' WHERE id=?", (plan['id'],))
        self.guard.prepare(force=True)
        self.assertEqual(len(self.plans()), 1)
        self.assertTrue((self.root / row['path']).exists())
        with patch.object(space_guard.time, 'time', return_value=now + space_guard.RETRY_SECONDS + 2):
            self.guard.prepare(force=True)
        self.assertEqual(len(self.plans()), 2)

    def test_missing_cloud_or_drive_never_authorizes_or_prepares_removal(self):
        row = self.quiet_row()
        self.destinations.clear()
        self.save_destinations()
        self.guard.prepare(force=True)
        self.assertEqual(self.guard.status()['state'], 'needs-destination')
        self.assertFalse(self.plans())
        with patch.object(self.guard, 'capacity', side_effect=OSError('drive unavailable')):
            self.guard.prepare(force=True)
            self.assertEqual(self.guard.status()['state'], 'unavailable')
        self.assertTrue((self.root / row['path']).exists())

    def test_noncentral_node_never_creates_guard_work(self):
        self.quiet_row()
        self.ns['CFG']['central'] = False
        self.guard.prepare(force=True)
        self.assertFalse(self.plans())

    def test_native_tick_bypasses_exhausted_daily_caps_only_for_registered_guard(self):
        oldest = self.quiet_row(name='oldest-small.mkv', age=30, content=b'old')
        newer = self.quiet_row(name='newer-large.mkv', age=20, content=b'new' * 100)
        ordinary = self.quiet_row(name='ordinary.mkv', camera='pi3', age=10)
        config = fixtures.config(cameras=['pi3'])
        ordinary_plan = self.engine.plan(config)
        self.engine.approve(ordinary_plan['id'], True, once=True)
        self.engine.protect([ordinary], True)
        guard_plan, _ = self.prepare()
        self.engine.protect([ordinary], False)
        budget_key = 'budget-' + fixtures.policy.local_now(config).date().isoformat()
        with self.engine.db() as db:
            lifecycle.put(db, budget_key, dict(items=100, bytes=20 * GiB))

        def completed(plan_id, ordinal, item, policy_config):
            self.engine.record(plan_id, ordinal, item, 'complete', 'Mock verified worker')

        # A low-capacity native worker must retain age ordering for the guard,
        # even though ordinary emergency catch-up prefers larger video files.
        disk = fixtures.SimpleNamespace(free=self.free, total=self.total, used=self.total-self.free)
        with patch.object(lifecycle.shutil, 'disk_usage', return_value=disk), \
                patch.object(self.engine, 'execute', side_effect=completed) as execute:
            self.engine.tick()
            self.assertEqual(execute.call_args.args[0], guard_plan['id'])
            self.assertEqual(execute.call_args.args[2]['row']['id'], oldest['id'])
            self.engine.tick()
            self.assertEqual(execute.call_args.args[2]['row']['id'], newer['id'])
            self.engine.tick()
            self.assertEqual(execute.call_count, 2)
        with self.engine.db() as db:
            used = lifecycle.get(db, budget_key, {})
            self.assertEqual(used['items'], 102)
            self.assertEqual(used['bytes'], 20 * GiB + oldest['bytes'] + newer['bytes'])
            self.assertEqual(db.execute('SELECT state FROM lifecycle_plans WHERE id=?',
                                       (ordinary_plan['id'],)).fetchone()[0], 'waiting')
        self.assertTrue((self.root / ordinary['path']).exists())

    def test_native_pause_all_disables_space_guard_persistently(self):
        row = self.quiet_row()
        plan, _ = self.prepare()
        self.engine.pause()
        restarted = space_guard.SpaceGuard(self.ns)
        restarted.prepare(force=True)
        self.assertFalse(restarted.settings()['enabled'])
        self.assertEqual(self.plans()[0]['state'], 'cancelled')
        with self.engine.db() as db:
            self.assertFalse(self.engine.allowed(db, plan['id']))
        with patch.object(self.engine, 'execute') as execute:
            self.engine.tick()
        execute.assert_not_called()
        self.assertTrue((self.root / row['path']).exists())

    def test_rule_edit_pause_cancels_ordinary_batch_but_preserves_running_guard(self):
        self.quiet_row()
        ordinary = self.engine.plan(fixtures.config())
        self.engine.approve(ordinary['id'], True, once=True)
        guard_plan, _ = self.prepare()
        with self.engine.db() as db:
            db.execute("UPDATE lifecycle_plans SET state='running' WHERE id=?", (guard_plan['id'],))
        settings_before = self.guard.settings()
        runtime_before = self.runtime()

        self.engine.pause(include_space_guard=False)

        self.assertEqual(self.guard.settings(), settings_before)
        self.assertEqual(self.runtime(), runtime_before)
        with self.engine.db() as db:
            self.assertEqual(db.execute('SELECT state FROM lifecycle_plans WHERE id=?',
                                       (ordinary['id'],)).fetchone()[0], 'cancelled')
            self.assertEqual(db.execute('SELECT state FROM lifecycle_plans WHERE id=?',
                                       (guard_plan['id'],)).fetchone()[0], 'running')
            self.assertTrue(self.engine.allowed(db, guard_plan['id']))
        restarted = space_guard.SpaceGuard(self.ns)
        restarted.prepare(force=True)
        self.assertTrue(restarted.settings()['enabled'])
        self.assertEqual([p['id'] for p in self.plans(active_only=True)], [guard_plan['id']])

    def test_disable_or_protection_during_verified_transfer_keeps_original(self):
        for intervention in ('disable', 'protect'):
            with self.subTest(intervention=intervention):
                row = self.quiet_row(name=intervention + '.mkv')
                self.guard.save(dict(enabled=True, minimumFreeGiB=50, destination='google-drive-backup'))
                plan, items = self.prepare()
                item = next(i for i in items if i['row']['id'] == row['id'])
                ordinal = items.index(item)
                artifact = self.root / 'mock-archive.zip'
                artifact.write_bytes(b'fixture archive')
                data = dict(relative='.lifecycle/archives/' + 'a'*64 + '.zip',
                            sha=fixtures.archive.sha(artifact), bytes=artifact.stat().st_size)

                def verified(source, target, destination, rate, **kwargs):
                    self.assertTrue((self.root / row['path']).exists())
                    if intervention == 'disable':
                        self.guard.save(dict(enabled=False, minimumFreeGiB=50, destination='google-drive-backup'))
                    else:
                        self.engine.protect([row], True)
                    return dict(verifiedEpoch=time.time(), sha=data['sha'], bytes=data['bytes'],
                                path=target, destination=destination['id'])

                with patch.object(self.engine, 'artifact', return_value=data), \
                        patch.object(self.engine, 'artifact_path', return_value=artifact), \
                        patch.object(fixtures.archive, 'cloud_copy', side_effect=verified), \
                        patch.object(self.engine, 'quarantine') as quarantine:
                    with self.assertRaises(library_items.Refused):
                        self.engine.execute(plan['id'], ordinal, item, json.loads(plan['config']))
                quarantine.assert_not_called()
                self.assertTrue((self.root / row['path']).exists())

    def test_native_generic_failure_cools_down_across_restart_without_retry_storm(self):
        first = self.quiet_row(name='first.mkv', age=30)
        second = self.quiet_row(name='second.mkv', age=20)
        plan, _ = self.prepare()
        now = time.time()
        with patch.object(space_guard.time, 'time', return_value=now), \
                patch.object(self.engine, 'execute', side_effect=OSError('fixture provider failure')) as execute:
            self.engine.tick()
            self.assertEqual(execute.call_count, 1)
            retry = self.runtime()['nextAttemptEpoch']
            self.assertEqual(retry, now + space_guard.RETRY_SECONDS)
            self.engine.tick()
            self.assertEqual(execute.call_count, 1)
            restarted = space_guard.SpaceGuard(self.ns)
            self.ns['library_space_guard'] = restarted
            restarted.prepare(force=True)
            self.engine.tick()
            self.assertEqual(execute.call_count, 1)
        with patch.object(space_guard.time, 'time', return_value=retry + 1), \
                patch.object(self.engine, 'execute') as execute:
            self.engine.tick()
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[0], plan['id'])
        self.assertTrue((self.root / first['path']).exists())
        self.assertTrue((self.root / second['path']).exists())

    def test_destination_defaults_prefer_named_backup_then_sole_saved_destination(self):
        self.destinations.append(dict(id='second', name='Second', remote='second', folder='backup'))
        self.save_destinations()
        self.assertEqual(self.guard.settings()['destination'], 'google-drive-backup')
        self.destinations = self.destinations[1:]
        self.save_destinations()
        self.assertEqual(self.guard.settings()['destination'], 'second')
        self.destinations.append(dict(id='third', name='Third', remote='third', folder='backup'))
        self.save_destinations()
        self.assertEqual(self.guard.settings()['destination'], '')
        self.assertEqual(self.guard.status()['state'], 'needs-destination')

    def test_authorization_rechecks_drive_and_target_immediately_before_native_removal(self):
        row = self.quiet_row()
        plan, _ = self.prepare()
        for free, failure in ((100 * GiB, None), (60 * GiB, OSError('drive unplugged'))):
            with self.subTest(free=free, failure=failure):
                self.free = free
                with patch.object(self.guard, 'capacity', side_effect=failure,
                                  return_value=(free, self.total)):
                    with self.engine.db() as db:
                        with self.assertRaises(library_items.Refused):
                            self.engine.current(db, row, plan['id'])
                self.assertTrue((self.root / row['path']).exists())

    def test_force_does_not_bypass_empty_selection_retry_cooldown(self):
        now = time.time()
        with patch.object(space_guard.time, 'time', return_value=now) as clock:
            self.guard.prepare(force=True)
            retry = self.runtime()['nextAttemptEpoch']
            self.assertEqual(retry, now + space_guard.CHECK_SECONDS)
            self.quiet_row()
            self.guard.prepare(force=True)
            self.assertFalse(self.plans())
            clock.return_value = retry + 1
            self.guard.prepare(force=True)
        self.assertEqual(len(self.plans()), 1)

    def test_claims_bind_exact_revision_and_do_not_defer_guard_itself(self):
        row = self.quiet_row()
        plan, items = self.prepare()
        native = items[0]
        ordinary = copy.deepcopy(native)
        ordinary['rule']['id'] = 'ordinary-rule'
        self.assertFalse(self.guard.defer_item(plan['id'], native))
        self.assertTrue(self.guard.defer_item('ordinary-plan', ordinary))
        ordinary['row']['sha'] = 'new-revision'
        self.assertFalse(self.guard.defer_item('ordinary-plan', ordinary))
        self.assertTrue((self.root / row['path']).exists())


if __name__ == '__main__':
    unittest.main()
