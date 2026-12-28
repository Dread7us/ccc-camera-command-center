import contextlib
import copy
import hashlib
import io
import json
import os
import sys
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'deploy/pi4/app'))
import library_cloud_cache
import library_locations
import library_query
import library_workload
import lifecycle_archive
import media_orientation
from test_library_lifecycle import LifecycleTests, config


class LocationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=LifecycleTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.ns=self.fixture.ns;self.row=self.fixture.row;self.root=self.fixture.root
        self.locations=library_locations.Locations(self.ns)
        with self.ns['database']() as db:
            library_locations.ensure(db)
            db.execute('CREATE TABLE IF NOT EXISTS media_analysis(camera,id,source_sha,source_bytes,source_mtime,payload,PRIMARY KEY(camera,id))')
        self.locations.ready.set();self.ns['library_lifecycle']=self.fixture.engine
        self.ns['media_orientation']=media_orientation
        self.cache=library_cloud_cache.Cache(self.ns,self.locations);self.ns['library_cloud_cache']=self.cache
        self.destination=dict(id='drive',name='Google Drive',remote='drive',folder='Camera-Library')

    def cloud(self,row,snapshot=None):
        snapshot=snapshot or dict(rows=[row],metadata={})
        receipt=dict(path='cm5/videos/exact.zip',sha='a'*64,bytes=1000,verifiedEpoch=time.time(),originalPixels=True,sourceSha=row['sha'],destination='drive')
        self.locations.remember(row,snapshot,receipt,self.destination)
        return receipt

    def search(self,**query):
        with self.ns['database']() as db:
            return library_query.search(db,{k:[str(v)] for k,v in query.items()})

    def test_location_filter_deduplicates_dvr_plus_cloud(self):
        one=self.row(name='manual-one.mkv');two=self.row(name='motion-two.mkv');three=self.row(name='manual-three.mkv')
        self.cloud(two);self.cloud(three)
        with self.ns['database']() as db:db.execute('DELETE FROM files WHERE id=?',(three['id'],))
        expected={'all':3,'dvr':2,'cloud':2,'both':1,'cloud-only':1,'dvr-only':1}
        for location,count in expected.items():
            with self.subTest(location=location):self.assertEqual(self.search(location=location)[1]['total'],count)
        self.assertEqual(self.search(location='cloud-only')[0][0]['sha'],three['sha'])

    def test_cloud_only_search_and_stable_pagination_never_contact_provider(self):
        for i in range(12):
            row=self.row(name='motion-%02d.mkv'%i);self.cloud(row)
        with self.ns['database']() as db:db.execute('DELETE FROM files')
        with patch.object(lifecycle_archive,'command',side_effect=AssertionError('Listing must stay offline')):
            rows,first=self.search(location='cloud',limit=5)
            next_rows,_=self.search(location='cloud',limit=5,offset=5,snapshot=first['snapshot'])
            self.assertFalse({r['id'] for r in rows}&{r['id'] for r in next_rows})
            newer=self.row(name='motion-later.mkv');self.cloud(newer)
            self.assertEqual(self.search(location='cloud',snapshot=first['snapshot'])[1]['total'],12)

    def test_cloud_analysis_is_searchable_after_original_and_metadata_are_removed(self):
        row=self.row();analysis=dict(complete=True,detections=[dict(label='car',score=.9,boxNormalized=[.1,.2,.5,.8])])
        metadata={'media_analysis':[dict(camera=row['camera'],id=row['id'],source_sha=row['sha'],source_bytes=row['bytes'],source_mtime=row['mtime'],payload=json.dumps(analysis))]}
        self.cloud(row,dict(rows=[row],metadata=metadata))
        with self.ns['database']() as db:db.execute('DELETE FROM files');db.execute('DELETE FROM media_analysis')
        self.assertEqual(self.search(location='cloud',q='car')[1]['total'],1)
        self.assertEqual(self.search(location='cloud',analysis='analyzed')[1]['total'],1)
        self.assertEqual(self.search(location='cloud',tag='dog')[1]['total'],0)

    def test_same_filename_new_dvr_revision_never_shadows_the_cloud_original(self):
        old=self.row();self.cloud(old);new=self.row(content=b'a new revision')
        self.assertEqual(self.search()[1]['total'],2)
        with self.ns['database']() as db:
            cloud=library_locations.get_row(db,old['camera'],old['id'],old['sha'])
            local=library_locations.get_row(db,new['camera'],new['id'],new['sha'])
        self.assertTrue(cloud['_cloud']);self.assertNotIn('_cloud',local)
        self.assertEqual(cloud['sha'],old['sha']);self.assertEqual(local['sha'],new['sha'])

    def test_unverified_lossy_or_mismatched_receipts_are_not_listed_as_cloud(self):
        row=self.row();receipt=self.cloud(row)
        with self.ns['database']() as db:db.execute('DELETE FROM library_cloud_copies')
        for change in ({'verifiedEpoch':0},{'originalPixels':False},{'sourceSha':'f'*64},{'bytes':0},{'sha':'invalid'},{'path':''}):
            with self.assertRaises(ValueError):self.locations.remember(row,dict(rows=[row],metadata={}),dict(receipt,**change),self.destination)
        self.assertEqual(self.search(location='cloud')[1]['total'],0)

    def test_new_source_revision_does_not_inherit_stale_detection_metadata(self):
        row=self.row();wrong=dict(camera=row['camera'],id=row['id'],source_sha='f'*64,source_bytes=row['bytes'],source_mtime=row['mtime'],payload='{"complete":true}')
        self.cloud(row,dict(rows=[row],metadata={'media_analysis':[wrong]}))
        with self.ns['database']() as db:db.execute('DELETE FROM files')
        self.assertEqual(self.search(analysis='analyzed')[1]['total'],0)

    def test_verified_archive_manifest_and_sidecar_orientation_are_indexed_exactly(self):
        row=self.row();meta={'orientation':dict(cameraRotation=180,mirrorHorizontal=False,mirrorVertical=False),'cameraLabel':'Outdoor camera'}
        side=self.row(name=Path(row['name']).stem+'.json',content=json.dumps(meta).encode())
        artifact=self.fixture.engine.artifact(row,config(action='archive',format='zip')['rules'][0])
        receipt=dict(path='cm5/exact.zip',sha=artifact['sha'],bytes=artifact['bytes'],verifiedEpoch=time.time(),originalPixels=True,sourceSha=row['sha'],destination='drive')
        with patch.object(self.cache,'poster'):
            self.locations.archive_verified(row,self.root/artifact['relative'],receipt,self.destination)
        with self.ns['database']() as db:record=self.locations.cloud(db,row)
        self.assertEqual(self.locations.orientation(record)['cameraRotation'],180)
        self.assertEqual(json.loads(record['payload'])['meta']['cameraLabel'],'Outdoor camera')

    def test_recovery_backfills_legacy_cloud_move_without_restoring_or_purging_trash(self):
        row=self.row();cfg=config(action='cloud_move',destination='drive',format='zip');plan=self.fixture.engine.plan(cfg)
        with patch.object(self.fixture.engine,'validate_connections'):self.fixture.engine.approve(plan['id'],True,once=True)
        item=dict(row=row,rule=cfg['rules'][0],ruleHash='hash')
        def uploaded(source,*args,**kwargs):return dict(path='cm5/legacy.zip',sha=lifecycle_archive.sha(source),bytes=Path(source).stat().st_size,verifiedEpoch=time.time(),destination='drive')
        with patch.object(self.fixture.engine,'destinations',return_value=[self.destination]),patch.object(lifecycle_archive,'cloud_copy',side_effect=uploaded):
            self.fixture.engine.execute(plan['id'],0,item,cfg)
            self.locations.backfill()
        self.assertEqual(self.search(location='cloud-only')[1]['total'],1)
        self.assertEqual(self.fixture.engine.status()['summary']['trashBytes'],row['bytes'])
        self.assertFalse(self.fixture.engine.settings()[1])

    def test_bounded_cache_keeps_active_jobs_and_refuses_unknown_files_or_symlinks(self):
        with self.ns['external']() as root:
            key='b'*64;directory=self.cache.directory(root,key)
            source=directory/'source.mkv';source.write_bytes(b'old cache')
            os.utime(directory,(0,0));self.cache.jobs[key]=dict(state='retrieving',updated=time.time())
            self.cache.trim(root)
            self.assertTrue(source.exists())
            self.cache.jobs[key]['state']='error';self.cache.trim(root)
            self.assertFalse(directory.exists())
            directory=self.cache.directory(root,key);(directory/'unknown.txt').write_text('not ours')
            os.utime(directory,(0,0));self.cache.trim(root)
            self.assertTrue((directory/'unknown.txt').exists())

    def test_low_space_cache_refusal_does_not_touch_original_or_catalog(self):
        row=self.row();self.cloud(row)
        with patch.object(library_cloud_cache.shutil,'disk_usage',return_value=SimpleNamespace(free=0)):
            with self.assertRaises(OSError):self.cache.trim(self.root,required=100)
        self.assertTrue((self.root/row['path']).exists());self.assertEqual(self.search()[1]['total'],1)

    def test_video_worker_resolves_cloud_revision_without_reimport_into_capture_catalog(self):
        row=self.row();self.cloud(row)
        with self.ns['database']() as db:db.execute('DELETE FROM files')
        self.ns['library_catalog_row']=library_locations.get_row
        pool=library_workload.Pool.__new__(library_workload.Pool);pool.ns=self.ns
        with self.ns['database']() as db:
            self.assertEqual(pool.catalog_row(db,row['camera'],row['id'],row['sha'])['sha'],row['sha'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM files').fetchone()[0],0)

    def test_download_verifies_archive_and_original_then_reuses_a_bounded_temporary_copy(self):
        row=self.row();cfg=config(action='archive',format='zip')
        artifact=self.fixture.engine.artifact(row,cfg['rules'][0]);body=(self.root/artifact['relative']).read_bytes()
        receipt=dict(path='cm5/exact.zip',sha=artifact['sha'],bytes=len(body),verifiedEpoch=time.time(),originalPixels=True,sourceSha=row['sha'],destination='drive')
        self.locations.remember(row,dict(rows=[row],metadata={}),receipt,self.destination)
        class Process:
            def __init__(self):self.stdout=io.BytesIO(body);self.returncode=0
            def wait(self,**kwargs):return 0
            def poll(self):return 0
            def kill(self):pass
        self.cache.slots.acquire();self.cache.jobs[self.cache.key(row)]=dict(state='queued',updated=time.time())
        with patch.object(lifecycle_archive,'destination',side_effect=lambda value:value),patch.object(lifecycle_archive,'command',return_value=['rclone']),patch.object(library_cloud_cache.subprocess,'Popen',return_value=Process()),patch.object(self.cache,'poster'),patch.object(self.cache,'properties'):
            self.cache.retrieve(row)
        self.assertEqual(self.cache.source(row).read_bytes(),b'original media')
        self.assertEqual(self.cache.prepare(row)[0]['state'],'ready')
        self.assertFalse((self.cache.source(row).parent/'archive.zip.part').exists())
        self.assertEqual(self.cache.reservations,{})

    def test_checksum_mismatch_never_publishes_a_cloud_source(self):
        row=self.row();self.cloud(row)
        process=SimpleNamespace(stdout=io.BytesIO(b'not the expected archive'),returncode=0,wait=lambda **kw:0,poll=lambda:0,kill=lambda:None)
        self.cache.slots.acquire();self.cache.jobs[self.cache.key(row)]=dict(state='queued',updated=time.time())
        with patch.object(lifecycle_archive,'destination',side_effect=lambda value:value),patch.object(lifecycle_archive,'command',return_value=['rclone']),patch.object(library_cloud_cache.subprocess,'Popen',return_value=process):
            self.cache.retrieve(row)
        self.assertEqual(self.cache.jobs[self.cache.key(row)]['state'],'error')
        with self.assertRaises(OSError):self.cache.source(row)
        self.assertTrue((self.root/row['path']).exists())

    def test_cloud_decoration_preserves_overlays_orientation_and_hides_private_receipts(self):
        from test_native_mjpeg_recording import storage_bridge as bridge
        for key in ('basic_item','analysis_detections','public_analysis_boxes','public_source_boxes'):
            if hasattr(bridge,key):self.ns[key]=getattr(bridge,key)
        row=self.row();analysis=dict(complete=True,coordinateSpace='display',detections=[dict(label='car',score=.9,boxNormalized=[.1,.2,.5,.8])])
        metadata={'media_analysis':[dict(camera=row['camera'],id=row['id'],source_sha=row['sha'],source_bytes=row['bytes'],source_mtime=row['mtime'],payload=json.dumps(analysis))],
            'media_orientation':[dict(camera=row['camera'],id=row['id'],source_sha=row['sha'],source_bytes=row['bytes'],source_mtime=row['mtime'],payload=json.dumps(dict(cameraRotation=180,mirrorHorizontal=False,mirrorVertical=False)))]}
        self.cloud(row,dict(rows=[row],metadata=metadata))
        with self.ns['database']() as db:
            db.execute('DELETE FROM files');item=self.locations.decorate(db,row,lambda *a,**kw:None)
        self.assertEqual(item['storage']['location'],'cloud');self.assertEqual(item['orientation']['cameraRotation'],180)
        self.assertEqual(item['labels'],['car']);self.assertEqual(item['detectionCount'],1)
        self.assertNotIn('payload',item);self.assertNotIn('remote',json.dumps(item['storage']))

    def test_cloud_video_omits_empty_moments_but_retains_full_sampling_timing(self):
        from test_native_mjpeg_recording import storage_bridge as bridge
        for key in ('basic_item','analysis_detections','public_analysis_boxes','public_source_boxes'):
            self.ns[key]=getattr(bridge,key)
        row=self.row();offsets=[.25+index*.5 for index in range(30)]
        frames=[dict(offsetSeconds=offset,detections=[]) for offset in offsets]
        frames[8]['detections']=[dict(label='sports ball',confidence=.9,boxNormalized=[.1,.2,.5,.8])]
        analysis=dict(complete=True,mediaKind='video',coordinateSpace='display',frames=frames,
                      sampling=dict(sampledFrames=30,offsetsSeconds=offsets,maxGapSeconds=.5))
        metadata={'media_analysis':[dict(camera=row['camera'],id=row['id'],source_sha=row['sha'],
                    source_bytes=row['bytes'],source_mtime=row['mtime'],payload=json.dumps(analysis))]}
        self.cloud(row,dict(rows=[row],metadata=metadata))
        with self.ns['database']() as db:
            db.execute('DELETE FROM files')
            item=self.locations.decorate(db,row,lambda *args,**kwargs:None)
        self.assertTrue(item['analyzed']);self.assertEqual(item['analysisFrames'],30)
        self.assertEqual([frame['offsetSeconds'] for frame in item['frames']],[4.25])
        self.assertEqual(item['analysisSources']['coral']['sampling']['displayToleranceSeconds'],.225)
        self.assertNotIn('offsetsSeconds',item['analysisSources']['coral']['sampling'])

    def test_handler_exposes_preparation_without_returning_a_partial_media_file(self):
        row=self.row();self.cloud(row)
        with self.ns['database']() as db:db.execute('DELETE FROM files')
        class Handler:
            def indexed_row(self,q):return None
            def indexed_path(self,row):return None
            def orientation(self,row):return {}
            def video_cache(self,row):return None
            def oriented_photo(self,row):return None
            def json(self,value,status=200):return value,status
        self.cache.install_handler(Handler,lambda req:('old',200),lambda req:('post',200))
        request=Handler();request.path='/cloud/prepare?camera='+row['camera']+'&id='+row['id']+'&sha='+row['sha']
        with patch.object(self.cache,'prepare',return_value=(dict(state='retrieving',receivedBytes=4,totalBytes=100),202)):
            result,status=request.do_GET()
        self.assertEqual(status,202);self.assertEqual(result['receivedBytes'],4)
        request.path='/play?camera='+row['camera']+'&id='+row['id']+'&sha='+row['sha']
        with patch.object(self.cache,'prepare',return_value=(dict(state='retrieving'),202)):
            self.assertEqual(request.do_GET()[1],202)

    def test_photo_properties_are_available_before_ready_without_a_video_probe(self):
        from PIL import Image
        content=io.BytesIO();Image.new('RGB',(320,240),'green').save(content,format='JPEG')
        row=self.row(name='manual-photo.jpg',kind='photos',content=content.getvalue());self.cloud(row)
        with patch.object(library_cloud_cache.subprocess,'run',side_effect=AssertionError('Photos do not need ffprobe')):
            self.cache.properties(row,self.root/row['path'])
        with self.ns['database']() as db:payload=json.loads(self.locations.cloud(db,row)['payload'])
        self.assertTrue(payload['properties']['available']);self.assertEqual(payload['properties']['width'],320)

    @unittest.skipUnless(Path('/proc/self/fd').is_dir(),'Linux descriptor-backed DVR mount')
    def test_cloud_paths_survive_mount_descriptor_release_and_revalidate_for_workers(self):
        row=self.row();self.cloud(row)
        @contextlib.contextmanager
        def leased_external(**kwargs):
            descriptor=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY)
            try:yield Path('/proc/self/fd')/str(descriptor)
            finally:os.close(descriptor)
        with patch.dict(self.ns,external=leased_external):
            with leased_external() as lease:
                source=self.cache.directory(lease,self.cache.key(row))/'source.mkv'
                source.write_bytes(b'original media')
                with patch.object(self.cache,'properties'):self.cache.publish(row,source)
            self.assertNotIn('/proc/self/fd',str(source))
            self.assertEqual(self.cache.prepare(row,start=False)[0]['state'],'ready')
            self.assertEqual(self.cache.source(row).read_bytes(),b'original media')
            self.cache.reserve_result(source.parent/('a'*64+'.fast.mp4'),100,'video-test')
            self.cache.release_result('video-test')


if __name__=='__main__':unittest.main()
