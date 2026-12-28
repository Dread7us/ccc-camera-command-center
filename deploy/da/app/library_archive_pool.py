"""Dynamic background archives sharing the existing restricted worker pool.

The DVR keeps cloud credentials, approvals and final removal authority. Enrolled
workers only receive exact members and return a verified portable ZIP over SSH.
"""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid
import zipfile

import workload_archive


class Deferred(OSError):pass


def get(ns):
    if 'backup_runtime' not in ns:ns['backup_runtime']=Archives(ns)
    return ns['backup_runtime']


def rank(candidates,job,ceiling,transfer_mbps):
    size=sum(e['bytes'] for e in job['entries']);result=[]
    for worker,value in candidates:
        if (value.get('archiveProtocol')!=workload_archive.PROTOCOL or not value.get('ready')
                or abs(time.time()-value.get('sampleEpoch',0))>15
                or 'archive-originals' not in value.get('capabilities',[]) or value.get('cpuPercent',100)>ceiling):continue
        score=max(.05,float(value.get('score',0)))
        compute=size/(score*(2e6 if job['compress'] else 25e6))
        transfer=0 if worker.get('local') else 2*size/(max(1,transfer_mbps)*1e6/8)
        result.append((compute+transfer,worker,value))
    return [(w,v) for _,w,v in sorted(result,key=lambda item:item[0])]


class Archives:
    def __init__(self,ns):
        self.ns=ns;self.lock=threading.RLock();self.progress=dict(stage='idle',message='Workers are checked when an approved archive is ready.');self.workers=[]

    def phase(self,stage,message,**extra):
        with self.lock:self.progress=dict(stage=stage,message=message,updated=time.time(),**extra)

    def status(self):
        import library_workload
        with self.lock:
            return dict(configured=library_workload.CONFIG.is_file(),**self.progress,workers=list(self.workers),
                policy='Fresh capacity checks; shared worker slots; interactive previews first. Cloud account credentials remain on the DVR.')

    def pool(self):
        import library_workload
        if not library_workload.CONFIG.is_file():return None
        if library_workload.POOL is None:
            with self.ns['MEDIA_LOCKS_GUARD']:
                if library_workload.POOL is None:library_workload.POOL=library_workload.Pool(self.ns)
        return library_workload.POOL

    def emergency_space(self):
        """Priority only for an approved registered guard below its minimum.

        Admission/temperature/source verification remain unchanged. Reserving a
        slot while cooling prevents another background encoder winning it first.
        """
        lifecycle = self.ns.get('library_lifecycle')
        guard = self.ns.get('library_space_guard')
        active = getattr(lifecycle, 'active_item', None)
        if not guard or not active:
            return False
        try:
            if not guard.is_plan(active[0]):
                return False
            settings = guard.settings()
            free, _ = guard.capacity()
            minimum = settings.get('minimumFreeGiB')
            return (settings.get('enabled') is True and type(minimum) is int
                    and minimum > 0 and free < minimum * 1024**3)
        except (OSError, ValueError, TypeError, KeyError):
            return False

    def recovery_space(self):
        """Quiet copying may continue until the registered recovery target.

        Critical worker reservations remain governed by emergency_space().
        Every local copy still passes the existing fresh resource guards.
        """
        lifecycle = self.ns.get('library_lifecycle')
        guard = self.ns.get('library_space_guard')
        active = getattr(lifecycle, 'active_item', None)
        if not guard or not active:
            return False
        try:
            if not guard.is_plan(active[0]):
                return False
            settings = guard.settings()
            free, total = guard.capacity()
            minimum = settings.get('minimumFreeGiB')
            if (settings.get('enabled') is not True or type(minimum) is not int
                    or not 1 <= minimum <= 16384 or type(free) is not int
                    or type(total) is not int or not 0 <= free <= total
                    or minimum * 1024**3 >= total - 1024**3):
                return False
            target = guard.thresholds(settings, total)[2]
            return (type(target) is int and minimum * 1024**3 <= target < total
                    and free < target)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
            return False

    def select(self,pool,job,ceiling):
        import library_workload
        config=pool.config();workers=config.get('archiveWorkers',config.get('workers',[]));emergency=self.emergency_space()
        if (not isinstance(workers,list) or len(workers)>16
                or any(not isinstance(w,dict) or not isinstance(w.get('id'),str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',w['id']) for w in workers)
                or len({w['id'] for w in workers})!=len(workers)):
            raise Deferred('Archive worker configuration needs review')
        sharing={w['id'] for w in config.get('backgroundWorkers',[]) if isinstance(w,dict) and isinstance(w.get('id'),str) and not w.get('local')}
        with pool.lock:
            # Reserve before probes, closing the dispatch-during-probe race.
            choices=[w for w in workers if w['id'] in sharing and pool.active.get(w['id'],{}).get('priority',40)>=40]
            if choices:
                chosen=max(choices,key=lambda w:getattr(pool,'capacities',{}).get(w['id'],{}).get('score',0))
                pool.archive_waiting_workers={chosen['id']};pool.archive_waiting_until=time.monotonic()+90
            idle=[w for w in workers if 'archive:'+w['id'] not in pool.active and pool.cooldowns.get(w['id'],0)<=time.monotonic()]
            active=set(pool.active)
        def inspect(worker):
            try:
                command,options=library_workload.transport(worker,config)
                result=subprocess.run(command,input=json.dumps(dict(action='archive-capacity',job=job)).encode()+b'\n',capture_output=True,timeout=library_workload.capacity_timeout(config),**options)
                if result.returncode or len(result.stdout)>16384:raise OSError('Worker unavailable or archive update required')
                value=json.loads(result.stdout)
                if value.get('archiveProtocol')!=workload_archive.PROTOCOL:raise OSError('Archive capability update required')
            except (OSError,ValueError,subprocess.SubprocessError):
                value=dict(ready=False,reasons=['Offline, unreachable, or archive capability unavailable'],sampleEpoch=time.time())
            return worker,value
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1,min(4,len(idle)))) as executor:
            readings=list(executor.map(inspect,idle))
        public=[]
        for worker in workers:
            value=next((v for w,v in readings if w['id']==worker['id']),dict(ready=False,reasons=['Archive worker busy'] if 'archive:'+worker['id'] in active else ['Worker reconnect cooldown'],sampleEpoch=time.time()))
            reasons=list(value.get('reasons',[]))
            if value.get('cpuPercent',0)>ceiling:reasons.append('Above archive CPU limit')
            public.append(dict(id=worker['id'],name=value.get('hostname',worker['id']),local=bool(worker.get('local')),
                ready=value.get('ready',False) and not reasons,reasons=reasons,cpuPercent=value.get('cpuPercent'),
                temperatureC=value.get('temperatureC'),availableMemoryBytes=value.get('availableMemoryBytes'),sampleEpoch=value['sampleEpoch']))
        with self.lock:self.workers=public
        ranked=rank(readings,job,ceiling,config.get('maxTransferMbps',40))
        for worker,value in ranked:
            with pool.lock:
                # An interactive job may have claimed the device during probes.
                if 'archive:'+worker['id'] in pool.active:continue
                parallel=value.get('parallelArchive') is True
                if worker['id'] in pool.active and (not parallel or worker['id'] in sharing):continue
                with pool.db() as db:
                    if db.execute("SELECT 1 FROM jobs WHERE state='queued' AND priority<=20 AND next_try<=? LIMIT 1",(time.time(),)).fetchone():
                        raise Deferred('Waiting behind interactive Library previews')
                slot='archive:'+worker['id'] if parallel else worker['id']
                pool.active[slot]=dict(job=job['key'],priority=90,tier='archive',operation='backup',process=None,
                    started=time.monotonic(),preempted=False,cancelled=False)
                pool.archive_waiting_until=time.monotonic()+90 if emergency else 0
                pool.archive_waiting_workers={worker['id']} if emergency else set()
            return dict(worker,archiveSlot=slot),config
        # When a small but capable node has a background encoder in the way,
        # yield that job and reserve only this device until the next placement
        # pass. Never suspend the entire pool or an interactive preview.
        finishing_wait=False
        with pool.lock:
            candidates=[]
            for worker,value in readings:
                active_job=pool.active.get(worker['id'])
                reasons=set(value.get('reasons',[]))
                allowed_reasons={'worker occupied','foreground CPU busy'}
                if emergency:allowed_reasons.add('temperature guard')
                if ((not active_job and not emergency) or active_job and active_job.get('priority',0)<40
                        or value.get('archiveProtocol')!=workload_archive.PROTOCOL
                        or abs(time.time()-value.get('sampleEpoch',0))>15
                        or value.get('totalMemoryBytes',0)<2*1024**3 or value.get('availableMemoryBytes',0)<512*1024**2
                        or reasons-allowed_reasons):continue
                deadline=(active_job.get('backgroundEncodingStarted',0)+130 if active_job and active_job.get('backgroundEncodingStarted') else active_job.get('backgroundTransferDeadline',0) if active_job else 0)
                finishing=(worker['id'] in sharing and active_job and active_job.get('backgroundRole') is True
                    and time.monotonic()<=deadline
                    and library_workload.background_running_healthy(value,time.time()))
                candidates.append((value.get('score',0),worker['id'],active_job,finishing))
            pool.archive_waiting_workers=set();pool.archive_waiting_until=0
            if candidates:
                _,identity,active_job,finishing=max(candidates,key=lambda item:item[0]);finishing_wait=bool(finishing)
                pool.archive_waiting_workers={identity};pool.archive_waiting_until=time.monotonic()+90
                if active_job and not finishing and active_job.get('process') is not None and not active_job.get('preempted') and time.monotonic()-active_job['started']>2:
                    active_job['preempted']=True
                    try:active_job['process'].terminate()
                    except OSError:pass
                    if active_job.get('quietScope'):
                        import library_workload
                        timer=threading.Timer(2,library_workload.kill_worker,args=(active_job['process'],active_job['quietScope']));timer.daemon=True;timer.start()
        raise Deferred('Finishing guarded background media preparation before the next archive' if finishing_wait else 'Waiting for a healthy archive worker; busy, low-memory and offline devices are skipped automatically')

    def prepare(self,target,entries,manifest,compress,ceiling):
        import library_workload
        pool=self.pool()
        if pool is None:return None
        manifest_bytes=json.dumps(manifest,sort_keys=True).encode()
        job=dict(version=workload_archive.PROTOCOL,entries=[dict(name=name,bytes=source.stat().st_size,sha=sha) for name,source,sha in entries],
                 manifestBytes=len(manifest_bytes),manifestSha=hashlib.sha256(manifest_bytes).hexdigest(),compress=compress)
        job['key']=workload_archive.signature(job);workload_archive.validate(job)
        # A stored original-quality offload is an I/O copy, not compression.
        # Avoid shipping the complete original to another device and back while
        # a critical, approved space guard is rebuilding recording headroom.
        if not compress:
            import library_local_archive
            cached=library_local_archive.reuse(self.ns,target,entries,manifest,self.phase)
            if cached is not None:return cached
        if not compress and self.recovery_space():
            config=pool.config()
            locals_=[w for w in config.get('workers',[]) if isinstance(w,dict) and w.get('local') is True
                     and isinstance(w.get('id'),str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',w['id'])]
            if len(locals_)==1 and library_local_archive.available(ceiling):
                identity=locals_[0]['id'];reserved=False
                with pool.lock:
                    if identity not in pool.active and 'archive:'+identity not in pool.active:
                        pool.active[identity]=dict(job=job['key'],priority=90,tier='archive',operation='backup',
                            process=None,started=time.monotonic(),preempted=False,cancelled=False)
                        reserved=True
                if reserved:
                    def yield_local():
                        with pool.lock:
                            active=pool.active.get(identity)
                            if not active or active.get('preempted') or active.get('cancelled'):return True
                            with pool.db()as db:
                                return bool(db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') AND priority<=20 AND next_try<=? LIMIT 1",(time.time(),)).fetchone())
                    try:
                        return library_local_archive.prepare(self.ns,target,entries,manifest,ceiling,
                            should_yield=yield_local,phase=self.phase)
                    except library_local_archive.Deferred as error:
                        self.phase('waiting',str(error))
                        raise Deferred(str(error)) from error
                    finally:
                        with pool.lock:pool.active.pop(identity,None)
                        pool.wake.set()
        self.phase('checking','Checking enrolled devices for spare archive capacity')
        try:worker,config=self.select(pool,job,ceiling)
        except Deferred as error:self.phase('waiting',str(error));raise
        process=None;temporary=None;timer=None;prepared=False;started=time.monotonic();name=worker['id'];slot=worker.get('archiveSlot','archive:'+name)
        self.phase('preparing','Preparing archive on '+name,worker=name,name=manifest.get('rows',[{}])[0].get('name',''),bytesSent=0,totalBytes=sum(e['bytes'] for e in job['entries']))
        try:
            command,options=library_workload.transport(worker,config)
            process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,**options)
            with pool.lock:
                pool.active[slot]['process']=process
                if pool.active[slot].get('preempted'):raise Deferred('Yielded to an interactive preview')
            rate=max(1,float(config.get('maxTransferMbps',40)))*1e6/8
            timer=threading.Timer(min(7200,1800+job['entries'][0]['bytes']/rate*3),process.kill);timer.daemon=True;timer.start()
            process.stdin.write(json.dumps(dict(action='archive',job=job)).encode()+b'\n');process.stdin.flush()
            first=library_workload.read_line(process.stdout)
            if first.get('state')!='accepted':raise Deferred(first.get('message','Archive worker became busy'))
            process.stdin.write(manifest_bytes)
            sent=0;transfer_start=time.monotonic()
            for entry,(_,source,_) in zip(job['entries'],entries):
                with source.open('rb') as original:
                    if os.fstat(original.fileno()).st_size!=entry['bytes']:raise OSError('Archive source changed during transfer')
                    remaining=entry['bytes'];before=os.fstat(original.fileno())
                    while remaining:
                        body=original.read(min(1024*1024,remaining))
                        if not body:raise OSError('Archive source was truncated')
                        remaining-=len(body)
                        process.stdin.write(body);sent+=len(body)
                        with self.lock:self.progress.update(bytesSent=sent,updated=time.time())
                        if not worker.get('local'):
                            delay=sent/rate-(time.monotonic()-transfer_start)
                            if delay>0:time.sleep(min(delay,.3))
                    after=os.fstat(original.fileno())
                    if (before.st_size,before.st_mtime_ns,before.st_ino)!=(after.st_size,after.st_mtime_ns,after.st_ino):
                        raise OSError('Archive source changed during transfer')
            process.stdin.flush()
            result=library_workload.read_line(process.stdout)
            while result.get('state')=='verifying':
                self.phase('verifying','Verifying every archive member on '+name,worker=name)
                result=library_workload.read_line(process.stdout)
            if (result.get('state')!='complete' or result.get('key')!=job['key'] or result.get('archiveProtocol')!=workload_archive.PROTOCOL
                    or result.get('membersVerified') is not True or not re.fullmatch('[a-f0-9]{64}',str(result.get('sha','')))):
                raise OSError('Worker archive could not be verified')
            size=result.get('bytes');maximum=sum(e['bytes'] for e in job['entries'])+len(manifest_bytes)+16*1024**2
            if type(size) is not int or not 0<size<=maximum:raise OSError('Worker archive size exceeds reserved budget')
            # Only an exact, active emergency cloud-offload reservation may use
            # the dedicated working buffer. Ordinary media retains its reserve.
            import library_playback_cache
            if not library_playback_cache.get(self.ns).emergency_receive(target,size):
                library_workload.receive_budget(target.parent,size,config)
            temporary=target.with_name(target.name+'.'+uuid.uuid4().hex+'.partial');digest=hashlib.sha256();remaining=size
            self.phase('receiving','Receiving verified archive from '+name,worker=name,totalBytes=size,bytesReceived=0)
            with temporary.open('xb') as output:
                while remaining:
                    body=process.stdout.read(min(1024*1024,remaining))
                    if not body:raise OSError('Worker archive transfer interrupted')
                    output.write(body);digest.update(body);remaining-=len(body)
                    with self.lock:self.progress.update(bytesReceived=size-remaining,updated=time.time())
                output.flush();os.fsync(output.fileno())
            if digest.hexdigest()!=result['sha']:raise OSError('Received archive checksum mismatch')
            process.stdin.close();process.wait(timeout=5)
            if process.returncode:raise OSError('Archive worker disconnected before completion')
            # Check the portable manifest and member identity without repeating
            # CPU-heavy decompression on the DVR.
            with zipfile.ZipFile(temporary) as zipped:
                if len(zipped.infolist())!=len(job['entries'])+1 or set(zipped.namelist())!={e['name'] for e in job['entries']}|{'manifest.json'}:raise OSError('Unexpected archive members')
                if zipped.getinfo('manifest.json').file_size!=len(manifest_bytes):raise OSError('Archive manifest size mismatch')
                if zipped.read('manifest.json')!=manifest_bytes:raise OSError('Archive manifest mismatch')
                if any(zipped.getinfo(e['name']).file_size!=e['bytes'] for e in job['entries']):raise OSError('Archive member size mismatch')
            if target.is_symlink() or target.exists():raise OSError('Archive target changed; original retained')
            os.replace(temporary,target);temporary=None
            self.phase('prepared','Archive verified on '+name,worker=name,elapsedSeconds=round(time.monotonic()-started,2))
            prepared=True
            return dict(sha=result['sha'],bytes=size,worker=name,workerVerified=True)
        except Exception as error:
            with pool.lock:
                if not pool.active.get(slot,{}).get('preempted'):
                    pool.cooldowns[name]=time.monotonic()+30
            self.phase('waiting','Archive preparation will retry; originals retained',worker=name)
            raise Deferred('Archive worker yielded or disconnected; retrying safely on available capacity') from error
        finally:
            if timer:timer.cancel()
            if process:
                if process.poll() is None:process.kill();process.wait(timeout=5)
                for stream in (process.stdin,process.stdout):
                    if stream and not stream.closed:
                        try:stream.close()
                        except OSError:pass
            if temporary is not None:temporary.unlink(missing_ok=True)
            # Keep this one background slot cool during verified cloud upload,
            # too. A paused/failed guard stops renewing the bounded lease.
            sharing={w['id'] for w in config.get('backgroundWorkers',[]) if isinstance(w,dict) and isinstance(w.get('id'),str) and not w.get('local')}
            # A verified remote result is now on the DVR. Only that opted-in
            # remote worker may do guarded background work during cloud I/O.
            emergency=self.emergency_space() and not (prepared and not worker.get('local') and name in sharing)
            with pool.lock:
                pool.active.pop(slot,None)
                pool.archive_waiting_until=time.monotonic()+90 if emergency else 0
                pool.archive_waiting_workers={name} if emergency else set()
            pool.wake.set()
