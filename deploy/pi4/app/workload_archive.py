"""Restricted archive operation for the existing authenticated media worker.

Only a bounded stream of named, checksum-bound members is accepted. No cloud
credentials, URLs, arbitrary filesystem paths, shell commands or source deletion.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import tempfile
import time
import zipfile

PROTOCOL = 1
MAX_BYTES = 8 * 1024**3
MAX_MANIFEST = 8 * 1024**2
MAX_MEMBERS = 32


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def signature(job):
    return fingerprint({k:v for k,v in job.items() if k!='key'})


def validate(job):
    if (not isinstance(job,dict) or set(job)!={'version','key','entries','manifestBytes','manifestSha','compress'}
            or job['version']!=PROTOCOL or type(job['compress']) is not bool
            or type(job['manifestBytes']) is not int or not 0<job['manifestBytes']<=MAX_MANIFEST
            or not re.fullmatch('[a-f0-9]{64}',str(job['manifestSha']))
            or not isinstance(job['entries'],list) or not 1<=len(job['entries'])<=MAX_MEMBERS):
        raise ValueError('Unsupported archive job')
    names=set();size=0
    for entry in job['entries']:
        if (not isinstance(entry,dict) or set(entry)!={'name','bytes','sha'}
                or not re.fullmatch(r'[A-Za-z0-9_.-]{1,180}',str(entry['name']))
                or '..' in entry['name'] or entry['name']=='manifest.json' or entry['name'] in names
                or type(entry['bytes']) is not int or not 0<=entry['bytes']<=MAX_BYTES
                or not re.fullmatch('[a-f0-9]{64}',str(entry['sha']))):
            raise ValueError('Unsafe archive member')
        names.add(entry['name']);size+=entry['bytes']
    if size>MAX_BYTES or size<=0 or signature(job)!=job['key']:
        raise ValueError('Archive signature or size mismatch')
    return job


def capacity(config,job=None,*,base=None):
    import workload_worker as worker
    value=dict(base if base is not None else worker.capacity(config))
    reasons=[x for x in value['reasons'] if x!='encoder tools unavailable']
    # A healthy multi-core, roomy device can reserve one background archive
    # beside its encoder. Small devices keep their existing single-task guard.
    parallel=(value.get('cores',1)>=4 and value['totalMemoryBytes']>=4*1024**3
              and value['availableMemoryBytes']>=1024**3 and value['cpuPercent']<=65)
    if parallel:reasons=[r for r in reasons if r!='worker occupied']
    # This is a general resource guard, not a Raspberry Pi model blacklist.
    # Small camera computers retain their memory for capture and live viewing.
    minimum=max(1024**3,int(config.get('archiveMinMemoryBytes',2*1024**3)))
    if value['totalMemoryBytes']<minimum:reasons.append('memory reserved for camera services on this device')
    if value['availableMemoryBytes']<512*1024**2:reasons.append('insufficient spare memory for background archives')
    if job:
        needed=sum(e['bytes'] for e in job['entries'])+job['manifestBytes']+16*1024**2
        if parallel and 'worker occupied' in value['reasons']:
            needed+=config.get('maxCacheBytes',4*1024**3)
        if sum(e['bytes'] for e in job['entries'])>min(MAX_BYTES,config.get('archiveMaxBytes',MAX_BYTES)):
            reasons.append('archive exceeds this worker working-size budget')
        if value['freeBytes']<config.get('reserveBytes',2*1024**3)+needed:
            reasons.append('archive working-space reserve')
    if (Path(config.get('cache',''))/'archive.lock').is_file() and worker.fcntl:
        with (Path(config['cache'])/'archive.lock').open('a') as lock:
            try:worker.fcntl.flock(lock,worker.fcntl.LOCK_EX|worker.fcntl.LOCK_NB)
            except BlockingIOError:reasons.append('archive worker occupied')
    value.update(archiveProtocol=PROTOCOL,ready=not reasons,reasons=reasons,parallelArchive=parallel,
                 capabilities=[*value.get('capabilities',[]),'archive-originals'])
    return value


def read_exact(stream,size):
    data=bytearray()
    while len(data)<size:
        part=stream.read(min(1024*1024,size-len(data)))
        if not part:raise OSError('Archive input transfer interrupted')
        data.extend(part)
    return bytes(data)


def assemble(config,job,stdin,emit,send=None):
    import workload_worker as worker
    root=worker.cache_root(config);temporary=None
    with (root/'archive.lock').open('a') as lock:
        try:worker.fcntl.flock(lock,worker.fcntl.LOCK_EX|worker.fcntl.LOCK_NB)
        except BlockingIOError:
            emit(dict(state='busy',message='Worker occupied'));return
        # Recheck after acquiring the shared archive/encoder slot.
        current=capacity(config,job)
        current['reasons']=[r for r in current['reasons'] if r!='archive worker occupied']
        if current['reasons']:
            emit(dict(state='busy',message='; '.join(current['reasons'])));return
        protected={job['key']+'.zip'};worker.cleanup(config,protected)
        target=root/(job['key']+'.zip')
        if target.is_symlink():raise OSError('Unsafe archive cache')
        started=time.monotonic();last=started;busy_samples=0
        def guard():
            nonlocal last,busy_samples
            now=time.monotonic()
            if now-started>min(7200,max(60,config.get('archiveTimeoutSeconds',3600))):
                raise OSError('Archive preparation time limit; retry on another worker')
            if now-last<2:return
            last=now;health=capacity(config,job)
            reasons=[r for r in health['reasons'] if r not in ('archive worker occupied','worker occupied','foreground CPU busy','archive working-space reserve')]
            busy_samples=busy_samples+1 if health['cpuPercent']>=95 else 0
            if reasons or busy_samples>=3:raise OSError('Worker yielded for camera health: '+('; '.join(reasons) or 'foreground CPU busy'))
        def stop(_signal,_frame):raise InterruptedError('Archive yielded or coordinator disconnected')
        previous={s:signal.signal(s,stop) for s in (signal.SIGHUP,signal.SIGTERM)}
        try:
            emit(dict(state='accepted',input='upload',archiveProtocol=PROTOCOL))
            manifest_bytes=read_exact(stdin,job['manifestBytes'])
            if hashlib.sha256(manifest_bytes).hexdigest()!=job['manifestSha']:
                raise OSError('Archive manifest transfer checksum mismatch')
            manifest=json.loads(manifest_bytes)
            if not isinstance(manifest,dict) or manifest.get('application')!='CCC Library archive':
                raise ValueError('Unsupported archive manifest')
            fd,name=tempfile.mkstemp(prefix='.archive-',suffix='.zip',dir=root);os.close(fd);temporary=Path(name)
            method=zipfile.ZIP_DEFLATED if job['compress'] else zipfile.ZIP_STORED
            with zipfile.ZipFile(temporary,'w',compression=method,compresslevel=9 if job['compress'] else None,allowZip64=True) as zipped:
                for entry in job['entries']:
                    digest=hashlib.sha256();remaining=entry['bytes']
                    with zipped.open(entry['name'],'w',force_zip64=True) as output:
                        while remaining:
                            body=stdin.read(min(1024*1024,remaining))
                            if not body:raise OSError('Archive member transfer interrupted')
                            remaining-=len(body);digest.update(body);output.write(body);guard()
                    if digest.hexdigest()!=entry['sha']:raise OSError('Archive source checksum mismatch')
                zipped.writestr('manifest.json',manifest_bytes)
            # Validate CRC and every source hash on the selected worker, not on
            # the busy DVR. The coordinator independently hashes received bytes.
            emit(dict(state='verifying',message='Checking archive members on worker'))
            with zipfile.ZipFile(temporary) as zipped:
                for entry in job['entries']:
                    digest=hashlib.sha256()
                    with zipped.open(entry['name']) as source:
                        for body in iter(lambda:source.read(1024*1024),b''):
                            digest.update(body);guard()
                    if digest.hexdigest()!=entry['sha']:raise OSError('Archive member verification failed')
                if zipped.read('manifest.json')!=manifest_bytes:raise OSError('Archive manifest changed')
            with temporary.open('r+b') as output:output.flush();os.fsync(output.fileno())
            os.replace(temporary,target);temporary=None
            emit(dict(state='complete',key=job['key'],sha=worker.checksum(target),bytes=target.stat().st_size,
                      archiveProtocol=PROTOCOL,membersVerified=True))
            if send:send(target)
            return target
        finally:
            for number,handler in previous.items():signal.signal(number,handler)
            if temporary is not None:temporary.unlink(missing_ok=True)
