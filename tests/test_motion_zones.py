"""Pure motion-zone validation, bounded geometry and state transitions."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy/pi4/app'))
import motion_zones as zones


def policy(**patch):
    result = dict(cameraId='physical-camera', enabled=True, settleSeconds=0,
                  zones=[dict(id='mailbox', name='Mailbox and fence',
                              rect=dict(x=0, y=0, width=.5, height=1),
                              thresholdPercent=2, pixelDelta=18,
                              confirmations=2, cooldownSeconds=10)])
    result.update(patch)
    return result


def frame(width=24, height=16, objects=(), brightness=100):
    data = bytearray([brightness] * (width * height))
    for x, y, w, h, value in objects:
        for yy in range(y, y+h):
            for xx in range(x, x+w):data[yy*width+xx] = value
    return bytes(data)


class Validation(unittest.TestCase):
    def test_unconfigured_and_empty_policies_are_off_without_default_zones(self):
        self.assertEqual(zones.normalize_policy(None)['zones'], [])
        self.assertFalse(zones.normalize_policy({})['enabled'])
        self.assertFalse(zones.normalize_policy(None, 'camera-2')['enabled'])
        self.assertEqual(zones.normalize_policy(None, 'camera-2')['cameraId'], 'camera-2')

    def test_normalization_has_safe_defaults_and_makes_an_independent_copy(self):
        original=policy();saved=deepcopy(original)
        result=zones.normalize_policy(original, 'physical-camera')
        self.assertEqual(original,saved)
        self.assertEqual(result['zones'][0]['minChangedCells'],3)
        self.assertTrue(result['brightnessCompensation'])
        self.assertEqual(result['viewBinding'],dict(positionId='',pan=None,tilt=None,orientationKey=''))
        result['zones'][0]['rect']['x']=.4
        self.assertEqual(original['zones'][0]['rect']['x'],0)

    def test_enabled_needs_camera_and_at_least_one_enabled_zone(self):
        for bad in [policy(zones=[]), policy(cameraId=''), policy(zones=[dict(policy()['zones'][0],enabled=False)])]:
            with self.assertRaises(ValueError):zones.normalize_policy(bad)
        self.assertEqual(zones.normalize_policy(policy(enabled=False,zones=[]))['zones'],[])

    def test_scoped_camera_unknown_fields_versions_and_id_validation(self):
        for bad in [policy(cameraId='../camera'),policy(extra=True),policy(version=2),policy(version=True)]:
            with self.assertRaises(ValueError):zones.normalize_policy(bad)
        with self.assertRaises(ValueError):zones.normalize_policy(policy(),'other-camera')
        for key,value in [('id','../../bad'),('name','mail\nbox'),('unknown',3)]:
            bad=policy();bad['zones'][0][key]=value
            with self.assertRaises(ValueError):zones.normalize_policy(bad)
        bad=policy();bad['zones']*=2
        with self.assertRaises(ValueError):zones.normalize_policy(bad)
        bad=policy();bad['zones']=[dict(bad['zones'][0],id=str(n)) for n in range(9)]
        with self.assertRaises(ValueError):zones.normalize_policy(bad)

    def test_nonfinite_boolean_numeric_and_nonboolean_flags_fail(self):
        for field in ['thresholdPercent','pixelDelta','confirmations','cooldownSeconds','minChangedCells']:
            for value in [True,float('inf'),float('nan'),'2',None]:
                bad=policy();bad['zones'][0][field]=value
                with self.subTest(field=field,value=value),self.assertRaises(ValueError):zones.normalize_policy(bad)
        for field in ['enabled','brightnessCompensation']:
            with self.assertRaises(ValueError):zones.normalize_policy(policy(**{field:1}))
        for field in ['pixelDelta','confirmations','minChangedCells']:
            bad=policy();bad['zones'][0][field]=2.5
            with self.assertRaises(ValueError):zones.normalize_policy(bad)
        for value in [True,float('nan'),-1,31]:
            with self.assertRaises(ValueError):zones.normalize_policy(policy(settleSeconds=value))

    def test_rectangles_are_normalized_bounded_and_never_zero_sized(self):
        for rect in [dict(x=0,y=0,width=.009,height=.3),dict(x=.9,y=0,width=.2,height=.2),
                     dict(x=0,y=-.1,width=.3,height=.3),dict(x=0,y=0,width=True,height=.3),
                     dict(x=0,y=0,width=.3),dict(x=0,y=0,width=float('nan'),height=.3)]:
            bad=policy();bad['zones'][0]['rect']=rect
            with self.assertRaises(ValueError):zones.normalize_policy(bad)

    def test_view_binding_is_optional_but_exact_and_valid_when_provided(self):
        good=policy(viewBinding=dict(positionId='a'*32,pan=200,tilt=650,orientationKey='1a2b3c'))
        self.assertEqual(zones.normalize_policy(good)['viewBinding']['pan'],200)
        for binding in [dict(pan=200),dict(pan=200,tilt=True),dict(pan=1001,tilt=650),
                        dict(positionId='bad/id'),dict(orientationKey='bad\nkey'),dict(extra=1)]:
            with self.assertRaises(ValueError):zones.normalize_policy(policy(viewBinding=binding))


class Detection(unittest.TestCase):
    def test_whole_frame_motion_outside_mailbox_does_not_trigger_inside_it(self):
        detector=zones.Detector(policy())
        detector.process(frame(),24,16,0,'view')
        for stamp,x in [(1,15),(2,16),(3,17)]:
            result=detector.process(frame(objects=[(x,3,3,3,150)]),24,16,stamp,'view')
            self.assertTrue(result['ready']);self.assertFalse(result['triggered'])
            self.assertEqual(result['zones'][0]['changedPercent'],0)

    def test_small_coherent_subject_uses_zone_denominator_and_two_consecutive_samples(self):
        detector=zones.Detector(policy());detector.process(frame(),24,16,0,'view')
        one=detector.process(frame(objects=[(2,3,3,3,150)]),24,16,1,'view')
        self.assertFalse(one['triggered']);self.assertEqual(one['zones'][0]['pixels'],192)
        self.assertEqual(one['zones'][0]['changedCells'],9)
        self.assertAlmostEqual(one['changedPercent'],4.688,places=3)
        two=detector.process(frame(objects=[(3,3,3,3,150)]),24,16,2,'view')
        self.assertTrue(two['triggered']);self.assertEqual(two['triggeredZones'],['mailbox'])
        self.assertEqual(two['zones'][0]['confirmations'],2)
        self.assertEqual(two['zones'][0]['changedCells'],6)

    def test_a_quiet_sample_breaks_confirmation_sequence(self):
        detector=zones.Detector(policy());base=frame();one=frame(objects=[(2,3,3,3,150)])
        detector.process(base,24,16,0);detector.process(one,24,16,1)
        quiet=detector.process(one,24,16,2)
        self.assertEqual(quiet['zones'][0]['confirmations'],0)
        again=detector.process(base,24,16,3)
        self.assertFalse(again['triggered'])

    def test_global_exposure_shift_is_reported_but_not_motion(self):
        detector=zones.Detector(policy());detector.process(frame(),24,16,0)
        one=detector.process(frame(brightness=130),24,16,1)
        self.assertEqual(one['brightnessShift'],30)
        self.assertEqual(one['rawChangedPercent'],100)
        self.assertEqual(one['changedPercent'],0)
        self.assertFalse(one['triggered'])
        two=detector.process(frame(brightness=90),24,16,2)
        self.assertEqual(two['brightnessShift'],-40)
        self.assertFalse(two['triggered'])

    def test_local_movement_survives_global_exposure_compensation(self):
        detector=zones.Detector(policy());detector.process(frame(),24,16,0)
        detector.process(frame(brightness=120,objects=[(2,3,3,3,170)]),24,16,1)
        result=detector.process(frame(brightness=140,objects=[(3,3,3,3,190)]),24,16,2)
        self.assertEqual(result['brightnessShift'],20)
        self.assertTrue(result['triggered'])
        self.assertEqual(result['zones'][0]['changedCells'],6)

    def test_optional_brightness_compensation_can_be_disabled_explicitly(self):
        detector=zones.Detector(policy(brightnessCompensation=False));detector.process(frame(),24,16,0)
        detector.process(frame(brightness=130),24,16,1)
        result=detector.process(frame(brightness=100),24,16,2)
        self.assertEqual(result['brightnessShift'],0)
        self.assertTrue(result['triggered'])

    def test_disconnected_noise_cells_do_not_become_a_motion_event(self):
        detector=zones.Detector(policy());detector.process(frame(),24,16,0)
        objects=[(1,1,1,1,150),(4,4,1,1,150),(8,8,1,1,150),(10,10,1,1,150)]
        result=detector.process(frame(objects=objects),24,16,1)
        self.assertGreater(result['rawChangedPercent'],2)
        self.assertEqual(result['changedPercent'],0)
        self.assertFalse(result['triggered'])

    def test_zone_cooldown_limits_triggers_but_preserves_motion_confirmation(self):
        value=policy();value['zones'][0].update(confirmations=1)
        detector=zones.Detector(value);detector.process(frame(),24,16,0)
        a=frame(objects=[(2,3,3,3,150)]);b=frame()
        result=detector.process(a,24,16,1);self.assertTrue(result['triggered'])
        for now,current in [(2,b),(3,a),(4,b),(5,a),(6,b),(7,a),(8,b),(9,a),(10,b)]:
            result=detector.process(current,24,16,now)
            self.assertTrue(result['zones'][0]['confirmed']);self.assertFalse(result['triggered'])
        self.assertTrue(detector.process(a,24,16,11)['triggered'])

    def test_disabled_zones_never_trigger_and_overlapping_zones_have_independent_state(self):
        value=policy();value['zones'].append(dict(value['zones'][0],id='fence',confirmations=1,enabled=False))
        detector=zones.Detector(value);detector.process(frame(),24,16,0)
        result=detector.process(frame(objects=[(2,3,3,3,150)]),24,16,1)
        self.assertFalse(result['zones'][1]['confirmed']);self.assertFalse(result['zones'][1]['enabled'])
        value['zones'][1]['enabled']=True;detector.reconfigure(value);detector.process(frame(),24,16,2)
        result=detector.process(frame(objects=[(2,3,3,3,150)]),24,16,3)
        self.assertEqual(result['triggeredZones'],['fence'])

    def test_view_changes_moving_and_settling_never_turn_camera_pan_into_motion(self):
        detector=zones.Detector(policy(settleSeconds=3))
        detector.process(frame(),24,16,0,'gate')
        for now in [1,2]:
            result=detector.process(frame(brightness=100+now*30),24,16,now,'gate')
            self.assertFalse(result['ready'])
        self.assertTrue(detector.process(frame(),24,16,3,'gate')['ready'])
        moved=detector.process(frame(),24,16,4,'mailbox',moving=True)
        self.assertFalse(moved['ready']);self.assertEqual(moved['reason'],'Camera is moving')
        for now in [5,6]:self.assertFalse(detector.process(frame(),24,16,now,'mailbox')['ready'])
        result=detector.process(frame(),24,16,7,'mailbox')
        self.assertTrue(result['ready']);self.assertFalse(result['triggered'])
        result=detector.process(frame(),24,16,8,'gate')
        self.assertFalse(result['ready']);self.assertEqual(result['reason'],'Settling after camera/view change')

    def test_missing_samples_clock_reversal_and_resolution_changes_reset_baselines(self):
        detector=zones.Detector(policy());detector.process(frame(),24,16,10)
        detector.process(frame(objects=[(2,3,3,3,150)]),24,16,11)
        gap=detector.process(frame(),24,16,20)
        self.assertFalse(gap['ready']);self.assertIn('timing gap',gap['reason'])
        self.assertFalse(detector.process(frame(objects=[(2,3,3,3,150)]),24,16,21)['triggered'])
        reversed_time=detector.process(frame(),24,16,1)
        self.assertFalse(reversed_time['ready']);self.assertIn('clock changed',reversed_time['reason'])
        resized=detector.process(frame(12,8),12,8,2)
        self.assertFalse(resized['ready']);self.assertIn('dimensions changed',resized['reason'])

    def test_policy_polling_does_not_clear_cooldown_or_confirmation_history(self):
        value=policy();detector=zones.Detector(value);detector.process(frame(),24,16,0)
        detector.process(frame(objects=[(2,3,3,3,150)]),24,16,1)
        detector.reconfigure(deepcopy(value))
        self.assertTrue(detector.process(frame(objects=[(3,3,3,3,150)]),24,16,2)['triggered'])
        detector.reconfigure(deepcopy(value))
        self.assertFalse(detector.process(frame(objects=[(4,3,3,3,150)]),24,16,3)['triggered'])

    def test_pause_rebuilds_baseline_without_losing_recent_cooldown(self):
        value=policy();value['zones'][0]['confirmations']=1
        detector=zones.Detector(value);detector.process(frame(),24,16,0)
        self.assertTrue(detector.process(frame(objects=[(2,3,3,3,150)]),24,16,1)['triggered'])
        detector.reset()
        self.assertFalse(detector.process(frame(),24,16,2)['ready'])
        result=detector.process(frame(objects=[(2,3,3,3,150)]),24,16,3)
        self.assertTrue(result['zones'][0]['confirmed']);self.assertFalse(result['triggered'])

    def test_duplicate_sample_time_cannot_supply_an_extra_confirmation(self):
        detector=zones.Detector(policy());detector.process(frame(),24,16,0)
        detector.process(frame(objects=[(2,3,3,3,150)]),24,16,1)
        repeated=detector.process(frame(objects=[(3,3,3,3,150)]),24,16,1)
        self.assertFalse(repeated['ready']);self.assertFalse(repeated['triggered'])
        # The duplicate did not replace the true preceding sample.
        self.assertTrue(detector.process(frame(objects=[(3,3,3,3,150)]),24,16,2)['triggered'])

    def test_bad_grids_are_bounded_and_rejected_without_mutating_baseline(self):
        detector=zones.Detector(policy());detector.process(frame(),24,16,0)
        for value,w,h in [(b'',24,16),(b'\0'*70000,350,200),([True]*384,24,16),
                          ([256]*384,24,16),(b'\0',True,1),(iter([1]),1,1)]:
            with self.subTest(w=w,h=h),self.assertRaises(ValueError):detector.process(value,w,h,1)
        one=detector.process(frame(objects=[(2,3,3,3,150)]),24,16,1)
        self.assertEqual(one['zones'][0]['confirmations'],1)

    def test_uniform_normalized_zone_preserves_relative_sensitivity_at_other_grid_size(self):
        # The same 25% normalized region fills 25% of its zone at two resolutions.
        value=policy();value['zones'][0].update(minChangedCells=1,thresholdPercent=20,confirmations=1)
        for w,h in [(20,20),(40,40)]:
            detector=zones.Detector(value);detector.process(frame(w,h),w,h,0)
            result=detector.process(frame(w,h,objects=[(0,0,w//4,h//2,150)]),w,h,1)
            self.assertEqual(result['changedPercent'],25)
            self.assertTrue(result['triggered'])


if __name__=='__main__':unittest.main()
