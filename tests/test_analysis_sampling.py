import copy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'deploy/pi4/app'))
from analysis_sampling import compact_video_analysis
import detection_quality


def prediction(label='person'):
    return dict(label=label, confidence=.9, boxNormalized=[.1, .1, .4, .6])


class AnalysisSamplingTests(unittest.TestCase):
    def payload(self):
        return dict(mediaKind='video', complete=True, sourceSha256='original-revision',
                    analyzedOrientation=dict(rotation=180),
                    sampling=dict(sampledFrames=4, maxGapSeconds=.5,
                                  offsetsSeconds=[.25, .75, 1.25, 1.75]),
                    frames=[dict(offsetSeconds=.25, detections=[]),
                            dict(offsetSeconds=.75, detections=[prediction('sports ball')]),
                            dict(offsetSeconds=1.25, detections=[], rejectedDetections=[dict(reason='frame-sized screen prediction')]),
                            dict(offsetSeconds=1.75, detections=[])])

    def test_removes_empty_records_and_offsets_but_keeps_exact_positive_metadata(self):
        payload=self.payload(); before=copy.deepcopy(payload)
        result=compact_video_analysis(payload)
        self.assertEqual(result['frames'], [before['frames'][1]])
        self.assertNotIn('offsetsSeconds', result['sampling'])
        self.assertEqual(result['sampling']['sampledFrames'], 4)
        self.assertEqual(result['sampling']['detectionFrames'], 1)
        self.assertEqual(result['sampling']['displayToleranceSeconds'], .225)
        self.assertEqual(result['sampling']['storage'], 'detections-only')
        self.assertTrue(result['complete'])
        self.assertEqual(result['sourceSha256'], before['sourceSha256'])
        self.assertEqual(result['analyzedOrientation'], before['analyzedOrientation'])
        self.assertEqual(payload, before)
        result['frames'][0]['detections'][0]['label']='changed result only'
        self.assertEqual(payload, before)

    def test_repeat_compaction_is_idempotent_and_rejections_remain_aggregate(self):
        once=compact_video_analysis(self.payload())
        self.assertEqual(compact_video_analysis(once), once)
        self.assertEqual(once['sampling']['omittedFrameRejections'],
                         dict(count=1,reasons=['frame-sized screen prediction']))
        summary=detection_quality.summarize(once)
        self.assertEqual(summary['rejected'], 1)
        self.assertEqual(summary['reasons'], ['frame-sized screen prediction'])
        self.assertEqual(summary['labels'], ['sports ball'])
        self.assertEqual(detection_quality.filtered(once)['quality']['rejected'], 1)

    def test_all_negative_video_remains_complete_and_not_pending(self):
        payload=self.payload();payload['frames'][1]['detections']=[]
        result=compact_video_analysis(payload)
        self.assertTrue(result['complete'])
        self.assertEqual(result['frames'], [])
        self.assertEqual(result['sampling']['sampledFrames'], 4)
        self.assertEqual(result['sampling']['detectionFrames'], 0)
        self.assertEqual(detection_quality.summarize(result)['labels'], [])
        self.assertEqual(detection_quality.summarize(result)['rejected'], 1)

    def test_rejections_on_positive_frames_are_counted_once_with_removed_frames(self):
        payload=self.payload()
        payload['frames'][1]['rejectedDetections']=[dict(reason='low confidence')]
        result=compact_video_analysis(payload)
        summary=detection_quality.summarize(result)
        self.assertEqual(summary['rejected'], 2)
        self.assertEqual(summary['reasons'], ['frame-sized screen prediction','low confidence'])
        self.assertEqual(detection_quality.summarize(compact_video_analysis(result)), summary)

    def test_single_sparse_positive_keeps_original_grid_tolerance(self):
        payload=dict(mediaKind='videos',complete=True,
                     frames=[dict(offsetSeconds=20,detections=[prediction()])],
                     sampling=dict(sampledFrames=64,maxGapSeconds=.5))
        result=compact_video_analysis(payload)
        self.assertEqual(result['sampling']['displayToleranceSeconds'], .225)
        self.assertEqual(result['sampling']['sampledFrames'], 64)
        self.assertEqual(compact_video_analysis(result), result)
        payload['sampling']['displayToleranceSeconds']=99
        self.assertEqual(compact_video_analysis(payload)['sampling']['displayToleranceSeconds'], .5)

    def test_nonvideo_payloads_and_malformed_sampling_are_safe(self):
        photo=dict(mediaKind='photos',detections=[prediction()],frames=[])
        result=compact_video_analysis(photo)
        self.assertEqual(result, photo);self.assertIsNot(result, photo)
        self.assertEqual(compact_video_analysis(None), None)
        payload=dict(frames=[None,dict(offsetSeconds=float('nan'),detections=[])],sampling={'omittedFrameRejections':{'count':'bad','reasons':None}})
        result=compact_video_analysis(payload)
        self.assertEqual(result['frames'], [])
        self.assertEqual(result['sampling']['displayToleranceSeconds'], .5)

    def test_analyze_video_progress_counts_empty_successes_and_decode_failure_is_incomplete(self):
        from test_coral_metadata import coral
        jpeg=b'\xff\xd8'+b'x'*1200+b'\xff\xd9'
        class NegativeAnalyzer:
            def analyze_bytes(self,*args,**kwargs):return dict(sourceWidth=320,sourceHeight=240,detections=[])
        calls=[]
        with patch.object(coral.subprocess,'run',side_effect=[SimpleNamespace(stdout='2')]+[SimpleNamespace(stdout=jpeg)]*4):
            result=coral.analyze_video(NegativeAnalyzer(),Path('unchanged.mkv'),max_frames=4,progress=lambda done,total:calls.append((done,total)))
        self.assertTrue(result['complete']);self.assertEqual(result['frames'],[])
        self.assertEqual(result['sampling']['sampledFrames'],4)
        self.assertEqual(calls,[(0,4),(1,4),(2,4),(3,4)])
        with patch.object(coral.subprocess,'run',side_effect=[SimpleNamespace(stdout='2'),SimpleNamespace(stdout=jpeg),SimpleNamespace(stdout=b'invalid'),SimpleNamespace(stdout=jpeg),SimpleNamespace(stdout=jpeg)]):
            result=coral.analyze_video(NegativeAnalyzer(),Path('unchanged.mkv'),max_frames=4)
        self.assertFalse(result['complete']);self.assertEqual(result['sampling']['sampledFrames'],3)
        self.assertEqual(result['frames'],[])


if __name__=='__main__':unittest.main()
