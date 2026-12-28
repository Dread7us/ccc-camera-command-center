"""Quiet stored ZIP preparation beside immutable originals; no cloud authority.

Only an already-approved, critical space-guard operation reaches this helper.
Exact source/member hashes and the normal cloud read-back still authorize removal.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import threading
import time
import uuid
import zipfile

GIB=1024**3
MAX_BUFFER=256*1024**2
MAX_TOTAL=512*1024**2
MAX_MANIFEST=8*1024**2
CHUNK=1024**2
MEMORY=re.compile(r'\.lifecycle/memory/[a-f0-9]{64}\.zip\Z')
LOCK=threading.RLock()


class Deferred(OSError):pass


class BoundedOutput:
    """Bound headers, members and central-directory writes before allocation."""
    def __init__(self,file,limit):self.file,self.limit=file,limit
    def write(self,data):
        if self.file.tell()+len(data)>self.limit:
            raise OSError('Archive exceeds its bounded working budget')
        return self.file.write(data)
    def __getattr__(self,name):return getattr(self.file,name)


def health():
    """Fresh host readings only; a missing measurement cannot enable local work."""
    import psutil
    cpu=float(psutil.cpu_percent(interval=.05))
    temperature=int(Path('/sys/class/thermal/thermal_zone0/temp').read_text())/1000
    available=int(psutil.virtual_memory().available)
    if not math.isfinite(cpu) or not math.isfinite(temperature):raise Deferred('Fresh host readings unavailable')
    return cpu,temperature,available


def available(ceiling,readings=health):
    try:
        limit=float(ceiling)
        if not math.isfinite(limit):return False
        limit=min(55,limit);samples=[]
        # Admission measures half a second instead of one noisy 50ms instant.
        # Heat, memory pressure and missing readings still reject immediately.
        # The running archive's 25% thread guard and foreground yielding remain
        # responsible for every chunk after this small admission-only window.
        for _ in range(10):
            cpu,temperature,memory=readings()
            if (not math.isfinite(cpu) or not 0<=cpu<=100
                    or not math.isfinite(temperature) or not 0<=temperature<65
                    or type(memory)is not int or memory<512*1024**2):return False
            samples.append(cpu)
        return sum(samples)/len(samples)<=limit
    except (OSError,ValueError,ImportError,TypeError,AttributeError,StopIteration,OverflowError):return False


class Guard:
    """Per-thread CPU token bucket, never a limit on the storage/camera service."""
    def __init__(self, ceiling, should_yield, *, clock=time.monotonic, cpu=time.thread_time,
                 sleeper=time.sleep, readings=health):
        self.clock,self.cpu,self.sleeper,self.readings=clock,cpu,sleeper,readings
        self.should_yield=should_yield;self.ceiling=min(55,float(ceiling))
        self.wall,self.used=clock(),cpu();self.started=self.wall;self.tokens=.005
        self.next_health=0;self.available=0
        self.high_cpu_samples=0;self.last_cpu_sample=None
        self.check(force=True)
        if os.name=='posix':
            # Linux priorities are per-thread; do not renice the coordinator.
            tid=threading.get_native_id()
            try:os.setpriority(os.PRIO_PROCESS,tid,max(19,os.getpriority(os.PRIO_PROCESS,tid)))
            except OSError:raise Deferred('Quiet archive thread priority unavailable') from None

    def check(self,force=False):
        now=self.clock();used=self.cpu()
        elapsed=max(0,now-self.wall);spent=max(0,used-self.used)
        self.tokens=min(.025,self.tokens+elapsed*.25)-spent
        if self.tokens<0:
            self.sleeper(min(.2,-self.tokens/.25))
            after=self.clock();self.tokens=min(.025,self.tokens+max(0,after-now)*.25)
            now=after
        self.wall,self.used=now,self.cpu()
        if now-self.started>300:raise Deferred('Quiet archive time limit; original retained')
        if self.should_yield():raise Deferred('Quiet archive yielded to an interactive preview')
        if force or now>=self.next_health:
            cpu,temperature,self.available=self.readings()
            self.next_health=now+1
            # Camera frames and encoder starts can produce a brief aggregate
            # CPU spike. Yield only to sustained CPU pressure; temperature and
            # interactive work remain immediate guards. Forced final checks may
            # occur close together, so do not count them as separate seconds.
            if self.last_cpu_sample is None or now-self.last_cpu_sample>=.75:
                self.high_cpu_samples=self.high_cpu_samples+1 if cpu>self.ceiling else 0
                self.last_cpu_sample=now
            if temperature>=65:
                raise Deferred('Waiting for DA to cool; originals retained')
            if self.high_cpu_samples>=3:
                raise Deferred('Waiting for sustained camera-processing load to settle; originals retained')
            if self.available<512*1024**2:raise Deferred('Memory reserved for camera services')


def registry(ns):
    with LOCK:return ns.setdefault('local_archive_buffers',{})


def retained_memory():
    """Count unique owned memfd inodes, including already-open HTTP readers."""
    total=0;seen=set()
    try:
        with os.scandir('/proc/self/fd')as descriptors:
            for count,entry in enumerate(descriptors):
                if count>=4096:raise OSError('Descriptor snapshot exceeds bound')
                try:
                    name=os.readlink(entry.path)
                    if not re.fullmatch(r'/memfd:ccc-offload-[a-f0-9]{64} \(deleted\)',name):continue
                    info=os.stat(entry.path);key=info.st_dev,info.st_ino
                    if key not in seen:total+=info.st_size;seen.add(key)
                except FileNotFoundError:continue
    except OSError:return None
    return total


def _retire(ns,relative,generation=None):
    """Release only the exact generated descriptor, never a reused descriptor."""
    with LOCK:
        value=registry(ns).get(relative)
        if value and generation is not None and value.get('generation')!=generation:return None
        value=registry(ns).pop(relative,None)
    if value:
        try:
            current=os.fstat(value['fd'])
            if (current.st_dev,current.st_ino)==(value.get('dev'),value.get('ino')):os.close(value['fd'])
        except OSError:pass
    return value


class MemoryPath(os.PathLike):
    def __init__(self,ns,relative):
        self.ns,self.relative=ns,relative
        with LOCK:self.generation=(registry(ns).get(relative)or{}).get('generation')
    def _entry(self):
        with LOCK:
            value=registry(self.ns).get(self.relative)
            if (not value or not value.get('sealed') or not self.generation
                    or value.get('generation')!=self.generation):
                raise FileNotFoundError('Temporary archive must be prepared again')
            info=os.fstat(value['fd'])
            if (info.st_dev,info.st_ino,info.st_size)!=(value['dev'],value['ino'],value['bytes']):
                raise OSError('Temporary archive identity changed')
            import fcntl
            required=fcntl.F_SEAL_WRITE|fcntl.F_SEAL_GROW|fcntl.F_SEAL_SHRINK|fcntl.F_SEAL_SEAL
            if fcntl.fcntl(value['fd'],fcntl.F_GET_SEALS)&required!=required:
                raise OSError('Temporary archive is not immutable')
            return value
    def __fspath__(self):return '/proc/'+str(os.getpid())+'/fd/'+str(self._entry()['fd'])
    def stat(self):return os.fstat(self._entry()['fd'])
    def is_file(self):return stat.S_ISREG(self.stat().st_mode)
    def is_symlink(self):return False
    def open(self,mode='rb'):
        if mode!='rb':raise ValueError('Prepared archive is read-only')
        # A new description through procfs has its own file offset. dup() would
        # share offsets between simultaneous archive readers.
        return open(os.fspath(self),mode)
    def unlink(self,missing_ok=False):
        if (not self.generation or _retire(self.ns,self.relative,self.generation) is None) and not missing_ok:
            raise FileNotFoundError('Temporary archive already released')


class MissingMemoryPath:
    """Recovery cleanup of a volatile buffer must never touch a disk pathname."""
    def unlink(self,missing_ok=False):
        if not missing_ok:raise FileNotFoundError('Temporary archive was lost on restart')
    def stat(self):raise FileNotFoundError('Temporary archive was lost on restart')
    def open(self,*args,**kwargs):raise FileNotFoundError('Temporary archive was lost on restart')
    def is_file(self):return False
    def is_symlink(self):return False


def resolve(ns,root,relative,allow_missing=False):
    if not isinstance(relative,str) or not MEMORY.fullmatch(relative):return None
    with LOCK:exists=relative in registry(ns)
    if exists:return MemoryPath(ns,relative)
    if allow_missing:return MissingMemoryPath()
    raise FileNotFoundError('Temporary archive must be prepared again; original retained')


def _identity(info):return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns


def _proof(entries,manifest):
    # createdEpoch is the time the ZIP was first built; reuse retains that true
    # timestamp, as the persistent existing-archive path already does.
    value={k:v for k,v in manifest.items()if k!='createdEpoch'}
    sources=[]
    for name,source,sha in entries:
        source=Path(source)
        if source.is_symlink():raise OSError('Archive source changed')
        sources.append([name,sha,list(_identity(source.stat()))])
    return hashlib.sha256(json.dumps([sources,value],sort_keys=True,separators=(',',':')).encode()).hexdigest()


def reuse(ns,target,entries,manifest,phase=None):
    relative='.lifecycle/memory/'+Path(target).name
    with LOCK:
        value=registry(ns).get(relative)
        if not value:return None
        try:
            if value.get('proof')!=_proof(entries,manifest):raise OSError('Archive source revision changed')
            MemoryPath(ns,relative)._entry()
            result=dict(value['result'])
        except (OSError,KeyError,TypeError,ValueError):
            _retire(ns,relative);return None
    if phase:phase('prepared','Original-quality archive checked and ready to upload',worker=result['worker'],memoryStaging=True)
    return result


def _build(output,entries,manifest_bytes,guard,sizes):
    expected={};revisions={}
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_STORED,allowZip64=True)as zipped:
        for name,source,sha in entries:
            source=Path(source)
            if (not re.fullmatch(r'[A-Za-z0-9_.-]{1,180}',name) or '..'in name
                    or name=='manifest.json' or name in expected or source.is_symlink()
                    or not re.fullmatch('[a-f0-9]{64}',sha)):
                raise OSError('Unsafe archive member')
            digest=hashlib.sha256()
            with source.open('rb')as original:
                before=os.fstat(original.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_size!=sizes[source]:
                    raise OSError('Archive source size changed')
                with zipped.open(name,'w',force_zip64=True)as destination:
                    remaining=before.st_size
                    while remaining:
                        body=original.read(min(CHUNK,remaining))
                        if not body:raise OSError('Archive source was truncated')
                        remaining-=len(body)
                        destination.write(body);digest.update(body);guard.check()
                    if original.read(1):raise OSError('Archive source grew during preparation')
                after=os.fstat(original.fileno())
            if _identity(before)!=_identity(after) or digest.hexdigest()!=sha:
                raise OSError('Archive source changed; original retained')
            expected[name]=sha;revisions[source]=_identity(before)
        with zipped.open('manifest.json','w')as destination:
            for offset in range(0,len(manifest_bytes),CHUNK):
                destination.write(manifest_bytes[offset:offset+CHUNK]);guard.check()
    output.flush();output.seek(0)
    with zipfile.ZipFile(output)as zipped:
        if set(zipped.namelist())!=set(expected)|{'manifest.json'} or len(zipped.infolist())!=len(expected)+1:
            raise OSError('Archive member set changed')
        for name,sha in expected.items():
            digest=hashlib.sha256()
            with zipped.open(name)as member:
                for body in iter(lambda:member.read(CHUNK),b''):digest.update(body);guard.check()
            if digest.hexdigest()!=sha:raise OSError('Archive member SHA-256 verification failed')
        if zipped.read('manifest.json')!=manifest_bytes:raise OSError('Archive manifest changed')
    for source,expected_identity in revisions.items():
        if source.is_symlink() or _identity(source.stat())!=expected_identity:
            raise OSError('Archive source changed before publication')
    output.seek(0);digest=hashlib.sha256();size=0
    for body in iter(lambda:output.read(CHUNK),b''):size+=len(body);digest.update(body);guard.check()
    guard.check(force=True)
    return dict(sha=digest.hexdigest(),bytes=size,worker=socket.gethostname(),workerVerified=True)


def prepare(ns,target,entries,manifest,ceiling,*,should_yield,phase,guard_factory=Guard):
    """Return one exact stored ZIP, with optional bounded sealed RAM staging."""
    target=Path(target)
    if target.is_symlink() or target.exists():raise OSError('Archive target exists')
    if not re.fullmatch(r'[a-f0-9]{64}\.zip',target.name):raise ValueError('Invalid archive target')
    manifest_bytes=json.dumps(manifest,sort_keys=True).encode()
    if (not isinstance(manifest,dict) or manifest.get('application')!='CCC Library archive'
            or not 0<len(manifest_bytes)<=MAX_MANIFEST or not 1<=len(entries)<=32):
        raise ValueError('Invalid archive manifest')
    previous=reuse(ns,target,entries,manifest,phase)
    if previous is not None:return previous
    binding=_proof(entries,manifest)
    # The lifecycle owns one archive operation. A previous failed operation is
    # no longer uploading when the next preparation starts. Readers that have
    # already opened an independent descriptor retain their own immutable data.
    with LOCK:obsolete=list(registry(ns))
    for old in obsolete:_retire(ns,old)
    sizes={Path(p):Path(p).stat().st_size for _,p,_ in entries}
    maximum=sum(sizes[Path(p)] for _,p,_ in entries)+len(manifest_bytes)+16*1024**2
    guard=guard_factory(ceiling,should_yield)
    relative='.lifecycle/memory/'+target.name
    memory=(os.name=='posix'and hasattr(os,'memfd_create')and maximum<=MAX_BUFFER
            and guard.available>=2*GIB+maximum)
    fd=None;temporary=None;memory_entry=False
    if memory:
        with LOCK:
            buffers=registry(ns)
            retained=retained_memory()
            memory=(retained is not None and retained+maximum<=MAX_TOTAL
                    and sum(v['budget']for v in buffers.values())+maximum<=MAX_TOTAL)
            if memory:
                import fcntl
                fd=os.memfd_create('ccc-offload-'+target.stem,os.MFD_CLOEXEC|os.MFD_ALLOW_SEALING)
                try:
                    os.fchmod(fd,0o600);info=os.fstat(fd)
                    buffers[relative]={'fd':fd,'budget':maximum,'sealed':False,'dev':info.st_dev,'ino':info.st_ino,
                        'generation':uuid.uuid4().hex};memory_entry=True
                except BaseException:os.close(fd);raise
    try:
        phase('preparing','Preparing original-quality footage for Google Drive',worker=socket.gethostname(),memoryStaging=memory)
        if not memory:
            import tempfile
            fd,name=tempfile.mkstemp(prefix='.quiet-archive-',suffix='.partial',dir=target.parent);temporary=Path(name)
        with os.fdopen(os.dup(fd),'w+b')as output:
            result=_build(BoundedOutput(output,maximum),entries,manifest_bytes,guard,sizes)
        if _proof(entries,manifest)!=binding:raise OSError('Archive source changed before publication')
        if result['bytes']>maximum:raise OSError('Stored archive exceeded its reservation')
        if memory:
            import fcntl
            fcntl.fcntl(fd,fcntl.F_ADD_SEALS,fcntl.F_SEAL_WRITE|fcntl.F_SEAL_GROW|fcntl.F_SEAL_SHRINK|fcntl.F_SEAL_SEAL)
            info=os.fstat(fd)
            result.update(relative=relative,memoryStaging=True)
            with LOCK:registry(ns)[relative].update(sealed=True,dev=info.st_dev,ino=info.st_ino,bytes=info.st_size,
                proof=binding,result=dict(result))
            fd=None;memory_entry=False
        else:
            os.fsync(fd);os.close(fd);fd=None
            if target.is_symlink() or target.exists():raise OSError('Archive target changed')
            os.link(temporary,target,follow_symlinks=False);temporary.unlink();temporary=None
        phase('prepared','Original-quality archive checked and ready to upload',worker=result['worker'],memoryStaging=memory)
        return result
    finally:
        if fd is not None:os.close(fd)
        if memory_entry:
            with LOCK:registry(ns).pop(relative,None)
        if temporary is not None:temporary.unlink(missing_ok=True)
