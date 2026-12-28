import contextlib
import copy
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'deploy/pi4/app'))
import lifecycle_archive as archive
import lifecycle_policy as policy
import library_lifecycle as lifecycle


def config(**updates):
    value=copy.deepcopy(policy.DEFAULT)
    rule=dict(id='rule-one',name='Old videos',enabled=True,cameras=['cm5'],kinds=['videos'],ageDays=7,
              fromDate='',toDate='',capture='all',keepNewest=0,action='trash',format='original',
              destination='',removeOriginal=False,requireCloud=False)
    rule.update(updates);value['rules']=[rule];return value


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.root=self.base/'drive';self.root.mkdir();self.path=self.base/'catalog.sqlite'
        @contextlib.contextmanager
        def db():
            connection=sqlite3.connect(self.path,timeout=2);connection.row_factory=sqlite3.Row
            connection.execute('CREATE TABLE IF NOT EXISTS files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))')
            connection.execute('CREATE TABLE IF NOT EXISTS media_orientation(camera TEXT,id TEXT,source_sha TEXT,source_bytes INTEGER,source_mtime INTEGER,payload TEXT,PRIMARY KEY(camera,id))')
            try:yield connection;connection.commit()
            except BaseException:connection.rollback();raise
            finally:connection.close()
        @contextlib.contextmanager
        def external(**kwargs):yield self.root
        self.ns=dict(database=db,external=external,CFG=dict(central=True,reserveBytes=0),BASE=self.base,
                     LIBRARY_LOCK=threading.RLock(),PURGE_LOCK=threading.Lock(),PLAY_JOBS_LOCK=threading.RLock(),PLAY_JOBS={},
                     _catalog_path_parts=lambda row:PurePosixPath(row['path']),THUMB_CACHE=self.base/'thumbs',PLAY_CACHE=self.base/'play')
        self.engine=lifecycle.Lifecycle(self.ns)
        # Existing lifecycle fixtures are local, disposable installations; never
        # contact the real enrolled pool when these tests run on the appliance.
        isolated=patch.object(lifecycle.library_archive_pool.Archives,'pool',return_value=None)
        isolated.start();self.addCleanup(isolated.stop)
        cpu=patch.dict(sys.modules,{'psutil':SimpleNamespace(cpu_percent=lambda **kwargs:0)})
        cpu.start();self.addCleanup(cpu.stop)

    def row(self,name='motion-cm5-20260101-120000.mkv',camera='cm5',age=20,kind='videos',content=b'original media'):
        key=hashlib.sha256((camera+name).encode()).hexdigest();rel=f'{camera}/{kind}/2026-01-01/{key[:16]}-{name}'
        target=self.root/rel;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
        row=dict(camera=camera,id=key,name=name,kind=kind,bytes=len(content),mtime=target.stat().st_mtime_ns,
                 epoch=time.time()-age*86400,path=rel,sha=hashlib.sha256(content).hexdigest())
        with self.ns['database']() as db:db.execute('INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?)',tuple(row.values()))
        return row

    def approve_once(self,cfg=None):
        p=self.engine.plan(cfg or config());self.engine.approve(p['id'],True,once=True);return p['id']

    def test_default_off_no_rules_and_read_only_status_does_not_delete(self):
        row=self.row();status=self.engine.status()
        self.assertFalse(status['enabled']);self.assertEqual(status['config']['rules'],[])
        self.engine.tick();self.assertTrue((self.root/row['path']).exists())

    def test_live_status_distinguishes_prepared_from_completed_and_uses_active_batch_limit(self):
        first=self.row(name='first.mkv');second=self.row(name='second.mkv')
        plan_id=self.approve_once(dict(config(),dailyGiB=40))
        self.engine.record(plan_id,0,dict(row=first,ruleHash='rule'),'complete','Done',freed=first['bytes'])
        self.engine.record(plan_id,1,dict(row=second,ruleHash='rule'),'prepared','Waiting for verification')
        self.engine.active_item=(plan_id,second['name'])
        status=self.engine.status();batch=status['plans'][0]
        self.assertEqual((batch['total'],batch['processed'],batch['completed']),(2,2,1))
        self.assertEqual(batch['skipped']+batch['failed'],0)
        self.assertTrue(batch['activeNow'])
        self.assertEqual(status['processing']['name'],second['name'])
        self.assertEqual(status['dailyBudget']['maxBytes'],40*1024**3)
        self.assertEqual(status['dailyBudget']['batchId'],plan_id)
        self.assertEqual(status['config']['dailyGiB'],20)

    def test_due_file_limit_takes_precedence_over_an_upcoming_warning(self):
        self.row()
        cfg=dict(config(),dailyItems=500,reviewEveryBatch=False)
        due=self.approve_once(dict(cfg,dailyGiB=40))
        upcoming=self.engine.plan(cfg,mode='scheduled')['id']
        budget_key='budget-'+policy.local_now(cfg).date().isoformat()
        with self.engine.db() as db:
            lifecycle.put(db,budget_key,dict(items=500,bytes=1024**3))

        status=self.engine.status();plans={p['id']:p for p in status['plans']}
        self.assertEqual(plans[upcoming]['waitTitle'],'Advance warning')
        self.assertEqual(plans[due]['waitTitle'],'Daily file limit reached')
        self.assertEqual(status['queueWait']['title'],'Daily file limit reached')
        self.assertEqual(status['queueWait']['nextEligibleEpoch'],status['dailyBudget']['resetEpoch'])
        self.assertIn('500 files counted across all batches',status['queueWait']['reason'])

        with self.engine.db() as db:
            lifecycle.put(db,budget_key,dict(items=12,bytes=20*1024**3))
        self.assertIsNone(self.engine.status()['queueWait'])

    def test_an_already_removed_recording_does_not_use_allowance_above_low_disk_threshold(self):
        row=self.row();plan=self.approve_once()
        with self.engine.db() as db:
            db.execute('DELETE FROM files WHERE id=?',(row['id'],))
        with patch.object(lifecycle.shutil,'disk_usage',return_value=SimpleNamespace(free=20,total=100)):
            self.assertTrue(self.engine.tick())
        status=self.engine.status()
        self.assertEqual(status['dailyBudget']['usedItems'],0)
        self.assertEqual(status['dailyBudget']['usedBytes'],0)
        self.assertEqual(self.engine.plan_detail(plan)['items'][0]['state'],'skipped')

    def test_preview_is_exact_and_excludes_metadata_new_media_other_devices_and_protection(self):
        old=self.row();self.row(name='new.mkv',age=1);self.row(name='other.mkv',camera='pi3');self.row(name='sidecar.json')
        p=self.engine.plan(config());self.assertEqual(p['count'],1)
        detail=self.engine.plan_detail(p['id']);self.assertEqual(detail['items'][0]['id'],old['id'])
        self.assertTrue((self.root/old['path']).exists());self.assertFalse(self.engine.settings()[1])
        self.engine.protect([lifecycle.item_key(old)],True);p=self.engine.plan(config());self.assertEqual(p['count'],0)

    def test_capture_date_filters_keep_newest_and_unknown_epoch_are_safe(self):
        self.row(name='manual-cm5-old.mkv');self.row(name='motion-cm5-older.mkv',age=30)
        self.assertEqual(self.engine.plan(config(capture='manual'))['count'],1)
        self.assertEqual(self.engine.plan(config(keepNewest=1))['count'],1)
        self.assertEqual(self.engine.plan(config(fromDate='2030-01-01'))['count'],0)
        with self.ns['database']() as db:db.execute('UPDATE files SET epoch=0')
        self.assertEqual(self.engine.plan(config())['count'],0)

    def test_invalid_policy_cannot_enable_or_run_actions(self):
        for key,value in [('ageDays',0),('keepNewest',True),('action','shell'),('format','tar-shell'),('cameras',['../']),('fromDate','yesterday')]:
            with self.subTest(key=key),self.assertRaises(ValueError):policy.validate(config(**{key:value}))
        with self.assertRaises(ValueError):policy.validate(config(format='h264',kinds=['photos']))
        with self.assertRaises(ValueError):policy.validate(dict(config(),enabled=True))

    def test_approval_required_expired_or_reused_plan_refused(self):
        self.row();p=self.engine.plan(config())
        with self.assertRaises(ValueError):self.engine.approve(p['id'],False)
        with self.engine.db() as db:db.execute('UPDATE lifecycle_plans SET expires=0.1 WHERE id=?',(p['id'],))
        with self.assertRaises(ValueError):self.engine.approve(p['id'],True)
        q=self.engine.plan(config());self.engine.approve(q['id'],True,once=True)
        with self.assertRaises(ValueError):self.engine.approve(q['id'],True)
        self.assertFalse(self.engine.settings()[1])

    def test_scheduled_plan_requires_review_by_default_and_warning_is_not_skipped(self):
        self.row();p=self.engine.plan(config(),mode='scheduled')
        self.assertEqual(p['state'],'pending_review')
        p=self.engine.plan(config());self.engine.approve(p['id'],True)
        with self.engine.db() as db:r=db.execute('SELECT * FROM lifecycle_plans WHERE id=?',(p['id'],)).fetchone()
        self.assertGreater(r['not_before'],time.time()+23*3600);self.assertTrue(self.engine.settings()[1])

    def test_quarantine_restore_and_metadata_preserved_with_automatic_protection(self):
        row=self.row()
        with self.ns['database']() as db:db.execute('INSERT INTO media_orientation VALUES(?,?,?,?,?,?)',(row['camera'],row['id'],row['sha'],row['bytes'],row['mtime'],'{"rotation":180}'))
        plan=self.approve_once();trash=self.engine.quarantine(row,plan,0,config())
        self.assertFalse((self.root/row['path']).exists())
        with self.engine.db() as db:self.assertIsNone(db.execute('SELECT * FROM files').fetchone());self.assertEqual(db.execute('SELECT COUNT(*) FROM library_item_deletions').fetchone()[0],1)
        self.engine.restore(trash)
        self.assertEqual((self.root/row['path']).read_bytes(),b'original media')
        with self.engine.db() as db:
            self.assertEqual(db.execute('SELECT payload FROM media_orientation').fetchone()[0],'{"rotation":180}')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM lifecycle_protection').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM library_item_deletions').fetchone()[0],0)

    def test_new_protection_or_changed_revision_after_review_prevents_removal(self):
        row=self.row();plan=self.approve_once();self.engine.protect([lifecycle.item_key(row)],True)
        with self.assertRaises(lifecycle.library_items.Refused):self.engine.quarantine(row,plan,0,config())
        self.engine.protect([lifecycle.item_key(row)],False)
        with self.ns['database']() as db:db.execute("UPDATE files SET sha=?",('f'*64,))
        with self.assertRaises(lifecycle.library_items.Refused):self.engine.quarantine(row,plan,0,config())
        self.assertTrue((self.root/row['path']).exists())

    def test_pause_prevents_removal_and_trash_expiry(self):
        row=self.row();plan=self.approve_once();self.engine.pause()
        with self.assertRaises(lifecycle.library_items.Refused):self.engine.quarantine(row,plan,0,config())
        plan=self.approve_once();trash=self.engine.quarantine(row,plan,0,config())
        with self.engine.db() as db:db.execute('UPDATE lifecycle_trash SET expires=0 WHERE id=?',(trash,))
        self.engine.expire_trash();self.assertTrue((self.root/'.lifecycle/trash'/trash/(row['id']+'.bin')).exists())

    def test_archive_zip_preserves_exact_bytes_and_annotations(self):
        row=self.row();result=self.engine.artifact(row,config(action='archive',format='zip')['rules'][0])
        with zipfile.ZipFile(self.root/result['relative']) as f:
            self.assertEqual(f.read(row['name']),b'original media');self.assertEqual(json.loads(f.read('manifest.json'))['sourceSha'],row['sha']);self.assertFalse(json.loads(f.read('manifest.json'))['lossy'])
        self.assertTrue((self.root/row['path']).exists())

    def test_archive_revision_mutation_does_not_authorize_source_removal(self):
        row=self.row();(self.root/row['path']).write_bytes(b'changed media!')
        with self.assertRaises(OSError):self.engine.artifact(row,config(action='archive',format='zip')['rules'][0])

    def test_cloud_failure_never_quarantines_and_does_not_mark_success(self):
        row=self.row();cfg=config(action='cloud_move',destination='drive',format='zip');p=self.engine.plan(cfg)
        with patch.object(self.engine,'validate_connections'):self.engine.approve(p['id'],True,once=True)
        item=dict(row=row,rule=cfg['rules'][0],ruleHash=policy.fingerprint(cfg['rules'][0]))
        with patch.object(self.engine,'destinations',return_value=[dict(id='drive',name='Drive',remote='drive',folder='CCC')]),patch.object(archive,'cloud_copy',side_effect=OSError('Offline')):
            with self.assertRaises(OSError):self.engine.execute(p['id'],0,item,cfg)
        self.assertTrue((self.root/row['path']).exists())
        with self.engine.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM lifecycle_trash').fetchone()[0],0)

    def test_cloud_move_verifies_before_trash_and_removes_its_staging_copy(self):
        row=self.row();cfg=config(action='cloud_move',destination='drive',format='zip');p=self.engine.plan(cfg)
        with patch.object(self.engine,'validate_connections'):self.engine.approve(p['id'],True,once=True)
        item=dict(row=row,rule=cfg['rules'][0],ruleHash=policy.fingerprint(cfg['rules'][0]));seen=[]
        def upload(source,*args,**kwargs):seen.append((self.root/row['path']).exists());return dict(verifiedEpoch=time.time(),bytes=Path(source).stat().st_size,sha=archive.sha(source))
        with patch.object(self.engine,'destinations',return_value=[dict(id='drive',name='Drive',remote='drive',folder='CCC')]),patch.object(archive,'cloud_copy',side_effect=upload):self.engine.execute(p['id'],0,item,cfg)
        self.assertEqual(seen,[True]);self.assertFalse((self.root/row['path']).exists());self.assertEqual(list((self.root/'.lifecycle/archives').glob('*.zip')),[])
        with self.engine.db() as db:r=db.execute('SELECT * FROM lifecycle_results').fetchone();self.assertEqual(r['state'],'complete');self.assertEqual(r['freed'],0)

    def test_unconfigured_cloud_and_unsafe_destination_paths_refused(self):
        with patch.object(archive,'remotes',return_value={'remotes':[]}):
            with self.assertRaises(ValueError):archive.destination(dict(id='one',name='One',remote='drive',folder='CCC'))
        for path in ('../x','/root','x:y','x//y','-bad','x\\y'):
            with self.subTest(path=path),self.assertRaises(ValueError):archive.folder(path)

    def test_verified_cloud_move_is_complete_even_if_staging_cleanup_fails(self):
        row=self.row();cfg=config(action='cloud_move',destination='drive',format='zip');p=self.engine.plan(cfg)
        with patch.object(self.engine,'validate_connections'):self.engine.approve(p['id'],True,once=True)
        item=dict(row=row,rule=cfg['rules'][0],ruleHash=policy.fingerprint(cfg['rules'][0]));unlink=Path.unlink
        def fail_staging(path,*args,**kwargs):
            if path.suffix=='.zip':raise OSError('Temporary cleanup unavailable')
            return unlink(path,*args,**kwargs)
        with patch.object(self.engine,'destinations',return_value=[dict(id='drive')]),patch.object(archive,'cloud_copy',return_value=dict(verifiedEpoch=time.time(),sha='a'*64,bytes=10)),patch.object(Path,'unlink',fail_staging):
            self.engine.execute(p['id'],0,item,cfg)
        self.assertFalse((self.root/row['path']).exists())
        with self.engine.db() as db:
            result=db.execute('SELECT * FROM lifecycle_results').fetchone()
            self.assertEqual(result['state'],'complete');self.assertTrue(json.loads(result['artifact'])['stagingRetained'])
            self.assertEqual(db.execute('SELECT state FROM lifecycle_trash').fetchone()[0],'held')

    def test_cloud_receipt_requires_full_matching_readback(self):
        source=self.base/'bundle.zip';source.write_bytes(b'cloud archive');dest=dict(id='drive',name='Drive',remote='drive',folder='CCC')
        for content in (b'cloud archive',b'wrong archive'):
            with self.subTest(content=content):
                process=MagicMock();process.stdout=io.BytesIO(content);process.returncode=0;process.poll.return_value=0
                with patch.object(archive,'destination',return_value=dest),patch.object(archive,'command',side_effect=lambda *args:['rclone',*args]),patch.object(archive.subprocess,'run',return_value=SimpleNamespace(returncode=0)) as upload,patch.object(archive.subprocess,'Popen',return_value=process) as readback:
                    if content==b'cloud archive':self.assertEqual(archive.cloud_copy(source,'cm5/test.zip',dest,4)['sha'],archive.sha(source))
                    else:
                        with self.assertRaisesRegex(OSError,'verification failed'):archive.cloud_copy(source,'cm5/test.zip',dest,4)
                self.assertIn('--immutable',upload.call_args.args[0]);self.assertIn('cat',readback.call_args.args[0]);self.assertEqual(source.read_bytes(),b'cloud archive')

    def test_encrypted_local_path_and_cycles_are_not_cloud_destinations(self):
        path=self.base/'rclone.conf';path.write_text('[drive]\ntype = drive\ntoken = private-test-token\n[encrypted]\ntype = crypt\nremote = drive:Camera-Library\n[localwrap]\ntype = crypt\nremote = /tmp/not-cloud\n[cycle]\ntype = crypt\nremote = cycle:test\n')
        path.chmod(0o600)
        with patch.object(archive,'CONFIG',path),patch.object(archive,'binary_path',return_value='rclone'),patch.dict(archive.CAPABILITIES,time=time.monotonic(),backends={'drive','crypt'}):
            result=archive.remotes()
        self.assertEqual([r['id'] for r in result['remotes']],['drive','encrypted']);self.assertNotIn('private-test-token',json.dumps(result))

    def test_usage_counts_exclude_sidecars_and_trash_total_is_not_a_page_subtotal(self):
        row=self.row();self.row(name='metadata.json');self.row(name='photo.jpg',kind='photos')
        with self.engine.db() as db:
            for index in range(105):db.execute('INSERT INTO lifecycle_trash VALUES(?,?,?,?,?,?,?,?)',(str(index),time.time(),time.time()+86400,'held',json.dumps(dict(rows=[row])),'plan',index,'held'))
        status=self.engine.status();self.assertEqual(sum(x['count'] for x in status['mediaUsage']),2)
        self.assertEqual(len(status['trash']),100);self.assertEqual(status['summary']['trashBytes'],105*row['bytes'])

    def test_existing_archive_path_does_not_allow_traversal(self):
        for path in ('../catalog.sqlite','.lifecycle/archives/anything.zip','/root/secret'):
            with self.assertRaises(ValueError):self.engine.artifact_path(self.root,path)

    def test_daily_budget_and_cpu_pause_preserve_original(self):
        row=self.row(content=b'x'*100);cfg=config();cfg['dailyItems']=1;self.approve_once(cfg)
        with self.engine.db() as db:lifecycle.put(db,'budget-'+policy.local_now(cfg).date().isoformat(),dict(items=1,bytes=0))
        with patch.dict(sys.modules,{'psutil':type('PS',(),{'cpu_percent':lambda **kwargs:0})}):self.engine.tick()
        self.assertTrue((self.root/row['path']).exists())

    def test_unknown_routes_and_cross_origin_posts_cannot_mutate(self):
        class Handler:
            def do_GET(self):self.result=('old',200)
            def do_POST(self):self.result=('old',200)
            def json(self,body,code=200):self.result=(body,code)
        self.ns.update(main=lambda:None,_same_site_json_request=lambda headers:False)
        lifecycle.install(Handler,self.ns);h=Handler();h.path='/lifecycle/activate';h.headers={};h.rfile=io.BytesIO(b'{}');h.do_POST();self.assertEqual(h.result[1],403)
        h.path='/recording';h.do_POST();self.assertEqual(h.result,('old',200))

    def test_changed_source_bytes_of_equal_length_cannot_be_trashed(self):
        row=self.row();plan=self.approve_once();(self.root/row['path']).write_bytes(b'x'*row['bytes'])
        with self.assertRaises(lifecycle.library_items.Refused):self.engine.quarantine(row,plan,0,config())
        self.assertTrue((self.root/row['path']).exists())

    def test_shared_sidecar_is_not_removed_with_only_one_jpeg(self):
        first=self.row(name='history-1.jpg',kind='photos');second=self.row(name='history-1.jpeg',kind='photos')
        sidecar=self.row(name='history-1.json',kind='photos',content=b'{"data":1}')
        p=self.approve_once(config(kinds=['photos']))
        self.engine.quarantine(first,p,0,config(kinds=['photos']))
        self.assertTrue((self.root/second['path']).exists());self.assertTrue((self.root/sidecar['path']).exists())

    def test_interruption_after_one_move_recovers_all_originals(self):
        row=self.row(name='history-1.jpg',kind='photos');side=self.row(name='history-1.json',kind='photos',content=b'{}')
        plan=self.approve_once(config(kinds=['photos']));replace=os.replace;calls=[]
        def fail_once(source,target):
            if str(target).endswith('.bin'):
                calls.append(str(target))
                if len(calls)==2:raise OSError('Simulated power interruption')
            return replace(source,target)
        with patch.object(lifecycle.os,'replace',side_effect=fail_once):
            with self.assertRaises(OSError):self.engine.quarantine(row,plan,0,config(kinds=['photos']))
        self.assertTrue((self.root/row['path']).exists());self.assertTrue((self.root/side['path']).exists())
        with self.engine.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM files').fetchone()[0],2)
            self.assertEqual(db.execute('SELECT state FROM lifecycle_trash').fetchone()[0],'restored')

    def test_pause_during_verified_cloud_copy_retains_original(self):
        row=self.row();cfg=config(action='cloud_move',destination='drive',format='zip');p=self.engine.plan(cfg)
        with patch.object(self.engine,'validate_connections'):self.engine.approve(p['id'],True,once=True)
        item=dict(row=row,rule=cfg['rules'][0],ruleHash=policy.fingerprint(cfg['rules'][0]))
        def upload(*args,**kwargs):self.engine.pause();return dict(verifiedEpoch=time.time(),sha='a'*64,bytes=10)
        with patch.object(self.engine,'destinations',return_value=[dict(id='drive')]),patch.object(archive,'cloud_copy',side_effect=upload):
            with self.assertRaises(lifecycle.library_items.Refused):self.engine.execute(p['id'],0,item,cfg)
        self.assertTrue((self.root/row['path']).exists())

    def test_completed_backup_can_flow_to_later_expiry_rule(self):
        row=self.row();cfg=config(action='cloud_copy',destination='drive',format='zip');second=copy.deepcopy(config()['rules'][0]);second['id']='later';cfg['rules'].append(second)
        p=self.engine.plan(cfg);item=dict(row=row,rule=cfg['rules'][0],ruleHash=policy.fingerprint(cfg['rules'][0]))
        self.engine.record(p['id'],0,item,'complete','Cloud verified',receipt=dict(sourceSha=row['sha'],originalPixels=True,verifiedEpoch=time.time()))
        p=self.engine.plan(cfg);self.assertEqual(self.engine.plan_detail(p['id'])['items'][0]['action'],'trash')

    def test_replaced_source_does_not_inherit_a_previous_revisions_completed_backup(self):
        row=self.row();cfg=config(action='cloud_copy',destination='drive',format='zip');p=self.engine.plan(cfg)
        item=dict(row=row,rule=cfg['rules'][0],ruleHash=policy.fingerprint(cfg['rules'][0]))
        self.engine.record(p['id'],0,item,'complete','Cloud verified',receipt=dict(sourceSha=row['sha'],originalPixels=True,verifiedEpoch=time.time()))
        changed=self.row(content=b'changed original bytes')
        self.assertEqual(row['id'],changed['id']);self.assertNotEqual(row['sha'],changed['sha'])
        second=self.engine.plan(cfg);self.assertEqual(second['count'],1)
        self.assertEqual(self.engine.plan_detail(second['id'])['items'][0]['action'],'cloud_copy')

    def test_cloud_without_verified_original_pixels_cannot_satisfy_exact_backup_requirement(self):
        row=self.row();cfg=config(requireCloud=True);p=self.approve_once(cfg)
        item=dict(row=row,rule=cfg['rules'][0],ruleHash=policy.fingerprint(cfg['rules'][0]))
        self.engine.record('old',0,item,'complete','Lossy only',receipt=dict(sourceSha=row['sha'],originalPixels=False,verifiedEpoch=time.time()))
        with self.assertRaises(lifecycle.Pending):self.engine.execute(p,0,item,cfg)
        self.assertTrue((self.root/row['path']).exists())

    def test_same_day_new_policy_does_not_silently_inherit_old_pending_batch(self):
        self.row();cfg=config();p=self.engine.plan(cfg);self.engine.approve(p['id'],True)
        changed=config(ageDays=8);new=self.engine.plan(changed);self.assertEqual(new['count'],1)
        self.engine.approve(new['id'],True)
        self.assertEqual(self.engine.plan_detail(p['id'])['state'],'cancelled')


if __name__=='__main__':unittest.main()
