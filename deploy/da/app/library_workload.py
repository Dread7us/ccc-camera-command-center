"""Persistent, priority-aware Library preparation over enrolled SSH workers.

Worker identity/transport is configuration, never a device-name branch. Fresh
CPU/RAM/thermal/disk capability checks decide placement. Originals are read-only.
"""
import concurrent.futures
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse

import workload_worker as media_worker
import library_items
import library_playback_cache

CONFIG=Path('/etc/camera-workload-pool.json')
POOL=None


class WorkerBusy(OSError):
    """Admission changed, or guarded background work yielded safely."""
    def __init__(self,message,retry_after=5,reason_code=None):
        super().__init__(message)
        self.retry_after=retry_after if type(retry_after) is int and 5<=retry_after<=900 else 5
        self.reason_code=reason_code


def read_line(stream):
    line=stream.readline(16385)
    if len(line)>16384 or not line:raise OSError('Worker connection closed')
    result=json.loads(line)
    if not isinstance(result,dict):raise OSError('Invalid worker response')
    return result


def transport(worker,config):
    script=config.get('workerScript','/opt/tcamera-hub/workload_worker.py')
    if worker.get('local'):
        return ['/usr/bin/python3',script],{}
    if (not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',worker['host']) or worker['host'].startswith('-')
            or not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}',worker['user'])):raise ValueError('Invalid enrolled worker')
    multiplex=[]
    # Reuse only within the coordinator's existing private key directory. This
    # avoids repeated Wi-Fi handshakes without a shared/public control socket.
    control=Path(config['identityFile']).parent
    try:
        if (os.name!='nt' and control.is_dir() and not control.is_symlink() and control.resolve()==control
                and control.stat().st_uid==os.geteuid() and not control.stat().st_mode&0o077
                and os.access(control,os.W_OK) and not os.statvfs(control).f_flag&os.ST_RDONLY):
            multiplex=['-o','ControlMaster=auto','-o','ControlPersist=90','-o','ControlPath='+str(control/'worker-%C')]
    except OSError:pass
    return ['/usr/bin/ssh','-T','-i',config['identityFile'],'-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','IPQoS=none',*multiplex,
            '-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+config['knownHostsFile'],
            '-o','ConnectTimeout='+str(max(3,min(12,int(config.get('connectTimeoutSeconds',8))))),'-o','ConnectionAttempts=1','-o','ServerAliveInterval=10',
            '-o','ServerAliveCountMax=3',worker['user']+'@'+worker['host'],'ccc-library-worker'],{}


def capacity_timeout(config):
    return max(8,min(20,int(config.get('capacityTimeoutSeconds',12))))


def worker_capacity(worker,config,job=None):
    command,options=transport(worker,config)
    p=subprocess.run(command,input=json.dumps({'action':'capacity','job':job}).encode()+b'\n',
                     capture_output=True,timeout=capacity_timeout(config),**options)
    if p.returncode:raise OSError('Worker unavailable or identity/access rejected')
    value=json.loads(p.stdout)
    if value.get('version')!=media_worker.VERSION:raise OSError('Incompatible worker')
    return value


def rank_workers(candidates,job,transfer_mbps=40):
    """Actual headroom, CPU capacity, and source locality; never hostname bias."""
    usable=[]
    for worker,capacity in candidates:
        if (not capacity.get('ready') or abs(time.time()-capacity.get('sampleEpoch',0))>15
                or 'preview-'+job['tier'] not in capacity.get('capabilities',[])):continue
        # Moving a 400-MB original has a measurable cost. Prefer the worker that
        # already holds its verified source when CPU headroom is comparable.
        transfer=0 if capacity.get('localSource') else job['bytes']/(max(1,float(transfer_mbps))*1e6/8)
        encode=job['width']*job['height']*job['fps']*job['duration']/max(.05,capacity.get('score',0))/20e6
        if job['tier']=='fast':encode*=.4
        usable.append((encode+transfer,worker,capacity))
    return [(worker,capacity) for _,worker,capacity in sorted(usable,key=lambda x:x[0])]


def reusable_capacity(previous, job_key, priority, now):
    """Only global negative admission results can span background job keys."""
    stamp = previous.get('sampleEpoch')
    if type(stamp) not in (int, float):
        return False
    age = now - stamp
    if previous.get('ready') is True:
        return previous.get('jobKey') == job_key and 0 <= age < 4
    reasons = previous.get('reasons')
    global_reasons = frozenset(('temperature guard', 'power or thermal throttling',
                                'foreground CPU busy', 'encoder tools unavailable'))
    return (priority >= 40 and previous.get('ready') is False and 0 <= age <= 10
            and isinstance(reasons, (list, tuple)) and bool(reasons)
            and all(isinstance(reason, str) and reason in global_reasons for reason in reasons))


def receive_budget(directory,size,config):
    # A remote worker's roomy disk cannot authorize filling the coordinator's
    # system card. Preserve its foreground-service reserve before receiving.
    reserve=max(0,int(config.get('cacheReserveBytes',2*1024**3)))
    if shutil.disk_usage(directory).free-size<reserve:
        raise OSError('Playback cache reserve reached; original recording is preserved')


def kill_worker(process,scope=None):
    """The encoder's scope outlives a killed transport unless explicitly stopped."""
    try:
        if scope:
            import background_media
            background_media.cancel(scope)
    except (OSError,subprocess.SubprocessError):
        pass
    finally:
        if process and process.poll() is None:process.kill()


def background_running_healthy(value,now):
    return (abs(now-value.get('sampleEpoch',0))<=15
            and value.get('backgroundGuardVersion')==1 and value.get('backgroundThreads')==1
            and type(value.get('backgroundMaxSeconds')) is int and 0<value['backgroundMaxSeconds']<=120
            and value.get('backgroundSourceHealthy') is True
            and value.get('cores',0)>=4 and value.get('totalMemoryBytes',0)>=3*1024**3
            and value.get('availableMemoryBytes',0)>=2*1024**3
            and isinstance(value.get('temperatureC'),(int,float)) and value['temperatureC']<70
            and isinstance(value.get('cpuPercent'),(int,float)) and value['cpuPercent']<70
            and value.get('currentThrottle')==0)


def background_capacity(value,now):
    """A spare enrolled worker, with generous foreground camera headroom."""
    return value.get('ready') is True and background_running_healthy(value,now) and value['cpuPercent']<=55


def reusable_background_policy(value,now):
    # A complete native reading can be ready for general work but unsuitable
    # for this stricter camera-safe role. Cache only node-level policy failures,
    # never a positive result or a job-specific RAM/disk/size rejection.
    return (value.get('version')==1 and type(value.get('ready')) is bool
            and all(key in value for key in ('cores','cpuPercent','temperatureC','currentThrottle','availableMemoryBytes','totalMemoryBytes'))
            and abs(now-value.get('sampleEpoch',0))<8
            and not (background_running_healthy(value,now) and value['cpuPercent']<=55))


class Pool:
    def catalog_row(self, db, camera, media_id, sha=''):
        resolver = self.ns.get('library_catalog_row')
        if resolver:return resolver(db,camera,media_id,sha)
        return db.execute('SELECT * FROM files WHERE camera=? AND id=?',(camera,media_id)).fetchone()

    def __init__(self,ns,config_path=CONFIG,autostart=True):
        self.ns=ns;self.path=Path(config_path);self.lock=threading.RLock();self.wake=threading.Event()
        self.active={};self.capacities={};self.cooldowns={};self.stopped=False;self.last_warm=0
        self.archive_waiting_until=0
        self.archive_waiting_workers=set()
        self.dbpath=ns['BASE']/'workload.sqlite';self.dbpath.parent.mkdir(parents=True,exist_ok=True)
        with self.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS jobs(key TEXT PRIMARY KEY,camera TEXT,id TEXT,tier TEXT,
                priority INTEGER,created REAL,updated REAL,state TEXT,attempts INTEGER,next_try REAL,
                worker TEXT,error TEXT,metadata TEXT,target TEXT,source TEXT)''')
            # Interactive admission is checked between archive chunks. Keep this
            # hot path independent of the number of historical background jobs.
            db.execute('CREATE INDEX IF NOT EXISTS jobs_dispatch ON jobs(state,priority,next_try)')
            db.execute("UPDATE jobs SET state='queued',next_try=0,worker='' WHERE state='running'")
            # Metadata sidecars share the archive's videos directory, but are
            # never encodable media. Retire only their queue records, not files.
            for row in db.execute("SELECT key,metadata FROM jobs WHERE state IN ('queued','error')").fetchall():
                try:playable=library_items.visible(dict(kind='videos',name=json.loads(row['metadata'])['name']))
                except (ValueError,KeyError,TypeError):playable=False
                if not playable:db.execute("UPDATE jobs SET state='ignored',error='Not playable media' WHERE key=?",(row['key'],))
        if autostart:threading.Thread(target=self.loop,daemon=True,name='library-capacity-queue').start()

    @contextlib.contextmanager
    def db(self):
        db=sqlite3.connect(self.dbpath,timeout=3);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA journal_mode=WAL')
            with db:yield db
        finally:db.close()

    def config(self):
        try:
            if self.path.is_symlink():return {}
            value=json.loads(self.path.read_text());workers=value.get('workers',[])
            if not isinstance(workers,list) or len(workers)>16:return {}
            return value
        except (OSError,ValueError,TypeError):return {}

    def describe(self,handler,row,tier):
        profile,key,source,target,_=handler.video_cache(row)
        if not profile.get('available'):
            profile=dict(cameraId='',cameraRotation=0,mirrorHorizontal=False,mirrorVertical=False)
        else:profile=self.ns['media_orientation'].normalize(profile)
        # A small revision-keyed probe avoids repeatedly reading large originals.
        cache=self.ns['BASE']/'workload-probes';cache.mkdir(mode=0o750,exist_ok=True)
        stamp=cache/(key+'.json')
        facts=dict(width=0,height=0,duration=0,fps=0)
        if stamp.is_file() and not stamp.is_symlink():
            try:
                cached=json.loads(stamp.read_text())
                if all(type(cached.get(k)) in (int,float) and cached[k]>0 for k in facts):facts=cached
            except (OSError,ValueError,TypeError):pass
        job=dict(sha=row['sha'],bytes=int(row['bytes']),name=row['name'],mtime=str(row['mtime']),tier=tier,
                 orientation=profile,width=facts['width'],height=facts['height'],duration=facts['duration'],fps=facts['fps'],relativePath=row['path'])
        job['key']=media_worker.job_key(job)
        if tier=='fast':target=target.with_name(key+'.fast.mp4')
        return job,source,target,key

    def ensure(self,handler,row,tier='full',priority=20,start=True):
        # HTTP handlers and warmers can retain a row after deletion has begun.
        # Serialize enqueue with deletion and always re-read the exact revision.
        # Already-prepared video bytes must remain readable during an unrelated
        # archive copy; returning JSON 202 to a <video> range request breaks it.
        # Without the lock, only check an existing cache -- never create a job.
        acquired=self.ns['LIBRARY_LOCK'].acquire(blocking=False)
        try:
            with self.ns['database']() as db:
                current=self.catalog_row(db,row['camera'],row['id'],row['sha'])
                if not current or any(current[k]!=row[k] for k in ('sha','bytes','mtime','path')):
                    return dict(state='deleted',error='This recording is no longer available. Refresh the Library.'),404
                return self._ensure(handler,row,tier,priority,start,ready_only=not acquired)
        finally:
            if acquired:self.ns['LIBRARY_LOCK'].release()

    def _ensure(self,handler,row,tier,priority,start,ready_only=False):
        if row['kind']!='videos' or not library_items.visible(row):raise ValueError('Not playable video media')
        if priority in (40,50) and not library_playback_cache.get(self.ns).warming_allowed():
            return dict(state='busy',message='Automatic previews are waiting for DVR working space; interactive playback remains available.',retryAfter=30),202
        job,source,target,legacy_key=self.describe(handler,row,tier)
        url='/storage/play?'+urllib.parse.urlencode({'camera':row['camera'],'id':row['id'],'sha':row['sha'],'tier':tier})
        if target.is_file() and not target.is_symlink() and target.stat().st_size>0 and target.stat().st_mtime_ns>=source.stat().st_mtime_ns:
            return dict(state='ready',url=url,tier=tier,cacheFile=target.name),200
        if ready_only:
            return dict(state='busy',message='An archive transfer is finishing; retrying automatically.',retryAfter=1),202
        now=time.time()
        # Promotion has to update the live reservation too, or the scheduler
        # can terminate a warmed preview that the user is now waiting to watch.
        promotions=[]
        with self.lock:
            for active in self.active.values():
                if active['job']==job['key']:
                    active['priority']=min(priority,active['priority'])
                    if active['priority']<=20 and active.get('quietScope') and not active.get('quietPromoted'):
                        promotions.append((active,active['quietScope']))
        with self.db() as db:
            existing=db.execute('SELECT * FROM jobs WHERE key=?',(job['key'],)).fetchone()
            if existing and existing['state'] in ('queued','running'):
                if priority<=20 and existing['state']=='queued' and existing['error'].startswith('Background preparation time budget: '):
                    db.execute('UPDATE jobs SET priority=min(priority,?),next_try=min(next_try,?),updated=? WHERE key=?',(priority,now,now,job['key']))
                    self.wake.set()
                elif priority<existing['priority']:db.execute('UPDATE jobs SET priority=? WHERE key=?',(priority,job['key']))
            elif start:
                count=db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
                if count>=64:return dict(state='busy',message='Preparation queue is busy; retrying automatically.',retryAfter=3),202
                attempts=existing['attempts'] if existing else 0
                # Failed jobs have a bounded automatic retry; a later explicit
                # request can start a fresh attempt after the cooldown.
                next_try=max(now,existing['next_try']) if existing else now
                if existing and attempts>=3 and now<existing['next_try']:
                    return dict(state='retrying',message=existing['error'],retryAfter=3),202
                db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (job['key'],row['camera'],row['id'],tier,priority,now,now,'queued',0,next_try,'','',json.dumps(job),str(target),str(source)))
                self.wake.set()
            elif not existing:return dict(state='idle',tier=tier),200
            state=db.execute('SELECT * FROM jobs WHERE key=?',(job['key'],)).fetchone()
        # Commit queue priority first. If the scope does not exist yet, its
        # helper rechecks this row after registration and uncaps before encoding.
        if promotions:
            import background_media
            for active,scope in promotions:
                if background_media.promote(scope):
                    with self.lock:active['quietPromoted']=True
        # Keep older cleanup guards aware of work; targeted deletion uses the
        # cancellation hook below instead of waiting for an encoder to finish.
        with self.ns['PLAY_JOBS_LOCK']:
            self.ns['PLAY_JOBS'][legacy_key+'.'+tier]={'state':'preparing' if state['state']=='running' else 'queued','updated':time.monotonic()}
        label=self.capacities.get(state['worker'],{}).get('hostname',state['worker'])
        return dict(state='preparing' if state['state']=='running' else 'queued',tier=tier,worker=label,
                    message=('Preparing '+('fast preview' if tier=='fast' else 'full-resolution video')+(' on '+label if label else '')),
                    retryAfter=1,attempts=state['attempts']),202

    @staticmethod
    def legacy_key(queued):
        return Path(queued['target']).stem.removesuffix('.fast')+'.'+queued['tier']

    def cancel(self,rows):
        revisions={(r['camera'],r['id']):(r['sha'],int(r['bytes']),str(r['mtime'])) for r in rows}
        keys=set();legacy=set()
        with self.ns['LIBRARY_LOCK'],self.lock:
            with self.db() as db:
                for queued in db.execute('SELECT * FROM jobs').fetchall():
                    signature=revisions.get((queued['camera'],queued['id']))
                    if signature is None:continue
                    metadata=json.loads(queued['metadata'])
                    if signature!=(metadata['sha'],int(metadata['bytes']),str(metadata['mtime'])):continue
                    keys.add(queued['key']);legacy.add(self.legacy_key(queued))
                    db.execute("UPDATE jobs SET state='cancelled',updated=?,error='Cancelled for Library deletion' WHERE key=?",
                               (time.time(),queued['key']))
            for active in self.active.values():
                if active['job'] not in keys:continue
                active['cancelled']=True
                process=active.get('process')
                if process is not None and process.poll() is None:
                    try:process.terminate()
                    except OSError:pass
                    # No waiting in the deletion request. The forced worker
                    # handles HUP/TERM; bound a transport that ignores TERM.
                    def reap(p=process,entry=active):
                        kill_worker(p,entry.get('quietScope'))
                    timer=threading.Timer(2,reap);timer.daemon=True;timer.start()
            with self.ns['PLAY_JOBS_LOCK']:
                for key in legacy:
                    if key in self.ns['PLAY_JOBS']:
                        self.ns['PLAY_JOBS'][key].update(state='cancelled',updated=time.monotonic())
        self.wake.set()
        return len(keys)

    def loop(self):
        while not self.stopped:
            try:
                self.dispatch()
                if time.monotonic()-self.last_warm>30:self.last_warm=time.monotonic();self.warm_recent()
            except Exception as error:
                print(json.dumps({'libraryWork':'scheduler-retry','reason':str(error)[-200:]}),flush=True)
            self.wake.wait(.75);self.wake.clear()

    def warm_recent(self):
        if not self.config().get('warmRecent',True):return
        if not library_playback_cache.get(self.ns).warming_allowed():return
        with self.db() as db:
            if db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]>=6:return
        with self.ns['database']() as db:
            rows=db.execute("SELECT * FROM files WHERE kind='videos' AND (lower(name) LIKE '%.mp4' OR lower(name) LIKE '%.mkv' OR lower(name) LIKE '%.webm' OR lower(name) LIKE '%.avi') AND epoch>? ORDER BY epoch DESC LIMIT 6",(time.time()-86400,)).fetchall()
        handler=object.__new__(self.ns['Handler'])
        for row in rows:
            try:self.ensure(handler,row,'fast',50)
            except Exception:pass

    def preempt_background(self,min_priority=1):
        with self.lock:
            choices=[v for v in self.active.values() if v['priority']>=min_priority and v['process'] is not None
                     and not v['preempted'] and time.monotonic()-v['started']>2]
            if not choices:return
            victim=max(choices,key=lambda x:x['priority']);victim['preempted']=True
            victim['process'].terminate()
            if victim.get('quietScope'):
                timer=threading.Timer(2,kill_worker,args=(victim['process'],victim['quietScope']));timer.daemon=True;timer.start()

    def dispatch(self):
        config=self.config();preview_workers=config.get('workers',[])
        if not preview_workers and not config.get('backgroundWorkers'):return
        automatic_allowed=library_playback_cache.get(self.ns).warming_allowed()
        with self.db() as db:
            jobs=db.execute("SELECT * FROM jobs WHERE state='queued' AND next_try<=? AND (? OR priority NOT IN (40,50)) ORDER BY priority,created LIMIT 8",(time.time(),automatic_allowed)).fetchall()
        for queued in jobs:
            background_role=queued['priority']>=40 and 'backgroundWorkers' in config
            workers=config.get('backgroundWorkers',[]) if background_role else preview_workers
            if (not isinstance(workers,list) or len(workers)>16
                    or any(not isinstance(w,dict) or not isinstance(w.get('id'),str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',w['id']) for w in workers)
                    or len({w['id'] for w in workers})!=len(workers)):
                raise OSError('Background worker configuration needs review')
            if not workers:continue
            # Do not spend a full snapshot of background capacity timeouts
            # ahead of a preview/analysis request submitted during this pass.
            with self.db() as db:
                if db.execute("SELECT 1 FROM jobs WHERE state='queued' AND next_try<=? AND priority<? AND (? OR priority NOT IN (40,50)) LIMIT 1",(time.time(),queued['priority'],automatic_allowed)).fetchone():
                    self.wake.set();return
            # An approved archive may reserve one capable background slot;
            # other workers and all interactive jobs remain available.
            with self.lock:
                reserved=getattr(self,'archive_waiting_workers',set()) if time.monotonic()<getattr(self,'archive_waiting_until',0) else set()
            archive=self.ns.get('backup_runtime')
            if reserved and archive and archive.emergency_space():
                with self.lock:
                    # Renew only the same still-live claim; a cancelled claim
                    # cannot be resurrected by a concurrent dispatch pass.
                    if self.archive_waiting_workers==reserved and time.monotonic()<self.archive_waiting_until:
                        self.archive_waiting_until=time.monotonic()+90
            with self.lock:idle=[w for w in workers if w['id'] not in self.active and (not background_role or 'archive:'+w['id'] not in self.active and not reusable_background_policy(self.capacities.get(w['id'],{}),time.time())) and self.cooldowns.get(w['id'],0)<=time.monotonic()
                and not (queued['priority']>=40 and w['id'] in reserved)]
            if not idle:
                if queued['priority']<=20:self.preempt_background(min_priority=queued['priority']+1)
                return
            job=json.loads(queued['metadata'])
            if not job['width']:
                try:
                    facts=media_worker.probe(Path(queued['source']))
                    job.update({k:facts[k] for k in ('width','height','duration','fps')});media_worker.validate(job)
                    stamp=Path(queued['target']).stem.removesuffix('.fast')+'.json'
                    path=self.ns['BASE']/'workload-probes'/stamp
                    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(facts));os.replace(temp,path)
                    with self.db() as db:db.execute("UPDATE jobs SET metadata=? WHERE key=? AND state='queued'",(json.dumps(job),queued['key']))
                    queued=dict(queued);queued['metadata']=json.dumps(job)
                except Exception as error:
                    attempts=queued['attempts']+1
                    with self.db() as db:db.execute("UPDATE jobs SET state=?,next_try=?,attempts=?,error=? WHERE key=? AND state='queued'",('error' if attempts>=3 else 'queued',time.time()+(300 if attempts>=3 else 30),attempts,str(error)[-160:],queued['key']))
                    continue
            def inspect(worker):
                previous=self.capacities.get(worker['id'],{})
                if reusable_capacity(previous,job['key'],queued['priority'],time.time()):return worker,previous
                try:
                    value=worker_capacity(worker,config,job);value['jobKey']=job['key'];return worker,value
                except Exception as error:
                    with self.lock:self.cooldowns[worker['id']]=time.monotonic()+10
                    return worker,dict(ready=False,reasons=['Worker temporarily unavailable'],sampleEpoch=time.time())
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4,len(idle))) as executor:
                readings=list(executor.map(inspect,idle))
            with self.lock:
                for w,cap in readings:self.capacities[w['id']]=cap
            if background_role:readings=[(w,cap) for w,cap in readings if background_capacity(cap,time.time())]
            ranked=rank_workers(readings,job,config.get('maxTransferMbps',40))
            if not ranked:
                if queued['priority']<=20:self.preempt_background(min_priority=queued['priority']+1)
                continue
            selected,_=ranked[0]
            with self.lock:
                if selected['id'] in self.active:continue
                if background_role and 'archive:'+selected['id'] in self.active:continue
                if (queued['priority']>=40 and selected['id'] in self.archive_waiting_workers
                        and time.monotonic()<self.archive_waiting_until):continue
                with self.db() as db:
                    result=db.execute("UPDATE jobs SET state='running',worker=?,updated=? WHERE key=? AND state='queued'",(selected['id'],time.time(),queued['key']))
                    if not result.rowcount:continue
                self.active[selected['id']]={'job':queued['key'],'priority':queued['priority'],'tier':queued['tier'],'process':None,'started':time.monotonic(),'preempted':False,'cancelled':False,'backgroundRole':background_role,'backgroundTransferDeadline':time.monotonic()+min(2400,650+job['bytes']/(5*1024**2)) if background_role else 0}
            threading.Thread(target=self.run,args=(dict(queued),selected,config),daemon=True,name='library-derivative').start()

    @library_playback_cache.writer
    def run(self,queued,worker,config):
        job=json.loads(queued['metadata']);target=Path(queued['target']);source=Path(queued['source']);temporary=None;process=None
        started=time.monotonic();quiet_scope=None;receive_lease=None
        try:
            # Re-resolve the catalog revision before opening the exact source.
            with self.ns['database']() as db:
                row=self.catalog_row(db,queued['camera'],queued['id'],job['sha'])
                if not row or row['sha']!=job['sha'] or row['bytes']!=job['bytes']:raise OSError('Source revision changed')
            command,options=transport(worker,config)
            process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,**options)
            with self.lock:
                active=self.active[worker['id']];active['process']=process
                if active.get('cancelled'):
                    process.terminate();raise OSError('Cancelled for Library deletion')
            timeout=threading.Timer(min(2400,650+job['bytes']/(5*1024**2)),lambda:kill_worker(process,quiet_scope));timeout.start()
            try:
                request={'action':'render','job':job}
                with self.lock:
                    active=self.active[worker['id']]
                    if active.get('backgroundRole'):request['background']=True
                # Quiet mode is administrator-controlled and applies only to
                # background jobs on this coordinator's local worker.
                if worker.get('local') and config.get('quietBackground') is True:
                    import background_media
                    with self.lock:
                        active=self.active[worker['id']]
                        request['background']=active['priority']>=40
                        if request['background']:
                            active['quietScope']=background_media.new_scope()
                            quiet_scope=active['quietScope']
                            request['backgroundScope']=active['quietScope']
                process.stdin.write(json.dumps(request).encode()+b'\n');process.stdin.flush()
                first=read_line(process.stdout)
                if first.get('state')=='busy':raise WorkerBusy(first.get('message','Worker is busy'))
                if first.get('state')!='accepted':raise OSError(first.get('message','Worker rejected the request'))
                if first.get('input')=='upload':
                    transferred=0;transfer_start=time.monotonic()
                    rate=max(1,float(config.get('maxTransferMbps',40)))*1e6/8
                    with source.open('rb') as original:
                        info=os.fstat(original.fileno())
                        if info.st_size!=job['bytes']:raise OSError('Source size changed')
                        for body in iter(lambda:original.read(1024*1024),b''):
                            process.stdin.write(body);transferred+=len(body)
                            if not worker.get('local'):
                                delay=transferred/rate-(time.monotonic()-transfer_start)
                                if delay>0:time.sleep(min(delay,.3))
                        process.stdin.flush()
                result=read_line(process.stdout)
                if request.get('background') is True and result.get('state')=='processing' and result.get('backgroundGuardVersion')==1:
                    with self.lock:self.active[worker['id']]['backgroundEncodingStarted']=time.monotonic()
                    result=read_line(process.stdout)
                if result.get('state')=='busy':
                    budget=request.get('background') is True and result.get('reasonCode')=='background-time-budget'
                    delay=result.get('retryAfter',5) if budget else 5
                    raise WorkerBusy(result.get('message','Camera health has priority'),retry_after=delay,reason_code='background-time-budget' if budget else None)
                if result.get('state')!='complete':raise OSError(result.get('message','Worker did not complete'))
                if result.get('job')!=job or not re.fullmatch(r'[a-f0-9]{64}',str(result.get('sha',''))):raise OSError('Worker result revision mismatch')
                size=result.get('bytes')
                if type(size) is not int or not 0<size<=media_worker.MAX_BYTES:raise OSError('Invalid derivative size')
                target.parent.mkdir(mode=0o750,parents=True,exist_ok=True)
                try:
                    lease=library_playback_cache.get(self.ns).reserve(target,size,reserve=max(2*1024**3,int(config.get('cacheReserveBytes',2*1024**3))))
                    lease.__enter__();receive_lease=lease
                except library_playback_cache.Busy as error:
                    raise WorkerBusy(str(error),retry_after=60) from error
                receive_budget(target.parent,size,config)
                cloud_cache=self.ns.get('library_cloud_cache')
                if cloud_cache:cloud_cache.reserve_result(target,size,queued['key'])
                temporary=target.with_name(target.name+'.'+__import__('uuid').uuid4().hex+'.tmp')
                remaining=size;digest=hashlib.sha256()
                with temporary.open('xb') as output:
                    while remaining:
                        body=process.stdout.read(min(1024*1024,remaining))
                        if not body:raise OSError('Derivative transfer interrupted')
                        remaining-=len(body);digest.update(body);output.write(body)
                if digest.hexdigest()!=result['sha']:raise OSError('Derivative checksum mismatch')
                process.stdin.close();process.wait(timeout=5)
                if process.returncode:raise OSError('Worker connection failed before verification')
                # Never publish a partial transfer, nor a result for deleted or
                # replaced media. Serialize the last revision check and atomic
                # publication with deletion, never the encoder or HTTP request.
                with self.ns['LIBRARY_LOCK'],self.ns['database']() as db,self.db() as queue_db:
                    row=self.catalog_row(db,queued['camera'],queued['id'],job['sha'])
                    state=queue_db.execute('SELECT state FROM jobs WHERE key=?',(queued['key'],)).fetchone()
                    if (not row or row['sha']!=job['sha'] or row['bytes']!=job['bytes'] or str(row['mtime'])!=str(job['mtime'])
                            or row['path']!=job['relativePath'] or not state or state['state']!='running'):raise OSError('Source deleted or preparation cancelled')
                    os.replace(temporary,target);temporary=None
                    queue_db.execute("UPDATE jobs SET state='ready',updated=?,error='' WHERE key=? AND state='running'",(time.time(),queued['key']))
                print(json.dumps({'libraryWork':'ready','tier':job['tier'],'worker':worker['id'],'seconds':round(time.monotonic()-started,2),'bytes':size}),flush=True)
            finally:timeout.cancel()
        except Exception as error:
            with self.lock:
                active=self.active.get(worker['id'],{});preempted=active.get('preempted',False);cancelled=active.get('cancelled',False)
            deferred=isinstance(error,WorkerBusy)
            if not preempted and not cancelled:
                with self.lock:self.cooldowns[worker['id']]=time.monotonic()+(5 if deferred else 30)
            attempts=queued['attempts']+(0 if preempted or deferred else 1)
            with self.db() as db:
                db.execute("UPDATE jobs SET state=?,attempts=?,next_try=?,updated=?,error=? WHERE key=? AND state='running'",
                    ('queued' if attempts<3 else 'error',attempts,time.time()+(2 if preempted else error.retry_after if deferred else min(300,5*2**attempts)),time.time(),
                     'Yielded to an interactive preview' if preempted else 'Background preparation time budget: '+str(error)[-450:] if deferred and error.reason_code=='background-time-budget' else 'Waiting for worker capacity: '+str(error)[-450:] if deferred else str(error)[-500:],queued['key']))
                if deferred and error.reason_code=='background-time-budget':
                    # Read priority atomically at UPDATE time. A concurrent
                    # explicit promotion must never inherit background backoff.
                    db.execute("UPDATE jobs SET next_try=min(next_try,?) WHERE key=? AND state='queued' AND priority<40",(time.time()+5,queued['key']))
            print(json.dumps({'libraryWork':'cancelled' if cancelled else 'retry','tier':job['tier'],'worker':worker['id'],'reason':str(error)[-500:]}),flush=True)
        finally:
            if receive_lease is not None:receive_lease.__exit__(None,None,None)
            cloud_cache=self.ns.get('library_cloud_cache')
            if cloud_cache:cloud_cache.release_result(queued['key'])
            if temporary is not None:temporary.unlink(missing_ok=True)
            was_running=process and process.poll() is None
            kill_worker(process,quiet_scope)
            if was_running:process.wait(timeout=5)
            with self.lock:self.active.pop(worker['id'],None)
            with self.ns['PLAY_JOBS_LOCK']:
                for key,state in list(self.ns['PLAY_JOBS'].items()):
                    if key==self.legacy_key(queued) and state.get('state')!='cancelled':state.update(state='ready',updated=time.monotonic())
            self.wake.set()

    def status(self):
        with self.db() as db:
            rows=db.execute("SELECT camera,id,tier,state,worker,attempts,error,updated FROM jobs WHERE state NOT IN ('ready','ignored','cancelled') ORDER BY priority,created LIMIT 20").fetchall()
            totals={r['state']:r['n'] for r in db.execute('SELECT state,COUNT(*) n FROM jobs GROUP BY state')}
        with self.lock:workers=[dict(id=k,**v) for k,v in self.capacities.items()]
        return dict(enabled=bool(self.config().get('workers')),workers=workers,jobs=[dict(r) for r in rows],totals=totals,
                    policy='Fresh resource/capability checks; interactive previews first; originals unchanged')


def install(handler,ns):
    old_get=handler.do_GET
    def pool():
        global POOL
        if POOL is None:
            with ns['MEDIA_LOCKS_GUARD']:
                if POOL is None:POOL=Pool(ns)
        return POOL
    def cancel(rows):
        if ns['CFG'].get('central') and CONFIG.is_file():return pool().cancel(rows)
        return 0
    ns['cancel_library_preparation']=cancel
    def get(request):
        parsed=urllib.parse.urlsplit(request.path);q=urllib.parse.parse_qs(parsed.query)
        prefix=ns['CFG'].get('publicPath','');path=parsed.path[len(prefix):] if prefix and parsed.path.startswith(prefix+'/') else parsed.path
        if not ns['CFG'].get('central') or not CONFIG.is_file():return old_get(request)
        try:
            if path=='/workload/status':return request.json(pool().status())
            if path!='/play':return old_get(request)
            row=request.indexed_row(q)
            if not row:return request.json({'error':'Not indexed'},404)
            if not library_items.visible(row):return request.json({'error':'Not playable media'},404)
            if row['kind']!='videos':return old_get(request)
            tier=q.get('tier',['full'])[0]
            if tier not in ('fast','full'):return request.json({'error':'Invalid video quality'},400)
            priority=0 if tier=='fast' else 20
            if q.get('background',['0'])[0]=='1':priority=40
            if q.get('prepare',['0'])[0]=='1' or q.get('status',['0'])[0]=='1':
                result,code=pool().ensure(request,row,tier,priority,start=q.get('status',['0'])[0]!='1')
                return request.json(result,code)
            result,code=pool().ensure(request,row,tier,priority)
            if code!=200:return request.json(result,code)
            _,_,target,_=pool().describe(request,row,tier)
            name=Path(row['name']).stem+('.preview.mp4' if tier=='fast' else '.mp4')
            return request.file(target,q.get('download',['0'])[0]=='1',content_type='video/mp4',download_name=name)
        except (OSError,ValueError,sqlite3.Error) as error:
            return request.json({'error':'Library preparation temporarily unavailable; your original is preserved.','detail':str(error)[-160:]},503)
    handler.do_GET=get
