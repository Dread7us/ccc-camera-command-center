"""Bounded reclamation of old generated playback; originals never enter this cache.

Queue/publication serialization uses LIBRARY_LOCK. Cache leases only briefly
hold their own lock and never acquire another application lock while holding it.
"""
import contextlib
import functools
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid

GIB=1024**3
QUOTA=8*GIB
MIN_AGE=24*3600
RANGE_GRACE=300
MAX_FILES=128
MAX_RECLAIM=8*GIB
MAX_SCAN=20000
FINAL=re.compile(r'[a-f0-9]{64}(?:\.[a-f0-9]{20})?(?:\.fast)?\.mp4\Z')


class Busy(OSError): pass


def get(ns):
    cache=ns.get('playback_cache_manager')
    if cache is None:
        with ns.get('MEDIA_LOCKS_GUARD') or ns['LIBRARY_LOCK']:
            cache=ns.get('playback_cache_manager')
            if cache is None:
                cache=Cache(ns);ns['playback_cache_manager']=cache
    return cache


class Cache:
    def __init__(self,ns):
        self.ns=ns;self.path=Path(ns['PLAY_CACHE']);self.lock=threading.RLock()
        self.pins={};self.last_use={};self.reservations={};self.started=time.monotonic()
        self.last_status={'state':'starting','removedFiles':0,'removedBytes':0}
        self.warm_check=None

    def warming_allowed(self):
        now=time.monotonic()
        with self.lock:
            if self.warm_check and 0<=now-self.warm_check[0]<30:return self.warm_check[1]
        guard=self.ns.get('library_space_guard')
        try:
            if guard is None:allowed=False
            else:
                settings=guard.settings()
                if type(settings.get('enabled')) is not bool:raise ValueError('Invalid space guard settings')
                if not settings['enabled']:allowed=True
                else:
                    minimum=settings['minimumFreeGiB']
                    if type(minimum) is not int or minimum<1:raise ValueError('Invalid space guard minimum')
                    free,_=guard.capacity()
                    allowed=free>=minimum*GIB+max(2*GIB,int(self.ns['CFG'].get('reserveBytes',2*GIB)))
        except (OSError,ValueError,KeyError,TypeError):allowed=False
        with self.lock:self.warm_check=(now,allowed)
        return allowed

    def key(self,path):
        path=Path(path)
        if not FINAL.fullmatch(path.name):return None
        try:
            parent=path.parent.stat();cache=self.path.stat()
            if (parent.st_dev,parent.st_ino)==(cache.st_dev,cache.st_ino):return path.name
        except OSError:pass
        return None

    @contextlib.contextmanager
    def lease(self,*paths):
        keys={key for path in paths if (key:=self.key(path)) is not None}
        with self.lock:
            for key in keys:
                self.pins[key]=self.pins.get(key,0)+1;self.last_use[key]=time.monotonic()
        try:yield
        finally:
            with self.lock:
                for key in keys:
                    count=self.pins.get(key,0)-1
                    if count>0:self.pins[key]=count
                    else:self.pins.pop(key,None)
                    self.last_use[key]=time.monotonic()

    def protections(self,root):
        """Call while LIBRARY_LOCK serializes new enqueues and publications."""
        protected=set()
        with self.ns['PLAY_JOBS_LOCK']:
            for key,row in self.ns['PLAY_JOBS'].items():
                if not isinstance(row,dict):raise Busy('Playback job snapshot unavailable')
                if row.get('state') in ('queued','preparing'):
                    base=key.removesuffix('.full').removesuffix('.fast')
                    protected.update((base+'.mp4',base+'.fast.mp4'))
        dbpath=Path(self.ns['BASE'])/'workload.sqlite'
        if dbpath.exists():
            if dbpath.is_symlink():raise Busy('Unsafe playback queue snapshot')
            with contextlib.closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
                rows=db.execute("SELECT source,target FROM jobs WHERE state IN ('queued','running') LIMIT 1025").fetchall()
                if len(rows)>1024:raise Busy('Playback queue snapshot exceeds safe bound')
                for row in rows:
                    for path in row:
                        if not isinstance(path,str):raise Busy('Incomplete playback queue snapshot')
                        key=self.key(path)
                        if key:protected.add(key)
        # Protect any catalog entry unexpectedly placed inside this directory.
        # Normal originals have versioned, non-cache names; no source file opens.
        with self.ns['database']() as db:
            rows=db.execute("SELECT path FROM files WHERE path GLOB '*.mp4' LIMIT 100001").fetchall()
            if len(rows)>100000:raise Busy('Original path snapshot exceeds safe bound')
            for row in rows:
                relative=Path(row[0])
                if relative.is_absolute() or '..' in relative.parts:raise Busy('Invalid original path snapshot')
                if FINAL.fullmatch(relative.name):
                    key=self.key(root/relative)
                    if key:protected.add(key)
        return protected

    @contextlib.contextmanager
    def directory(self,root):
        if self.path!=Path(self.ns['BASE'])/'video-playback' or self.path.is_symlink():
            raise Busy('Unrecognized playback cache directory')
        actual=self.path.resolve(strict=True)
        if actual==root.resolve(strict=True):raise Busy('Playback cache cannot be the originals directory')
        for source in (self.ns['CFG'].get('photos'),self.ns['CFG'].get('videos')):
            if source and actual==Path(source).resolve():raise Busy('Playback cache overlaps capture originals')
        fd=os.open(self.path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            info=os.fstat(fd)
            if info.st_dev!=root.stat().st_dev:raise Busy('Playback cache is not on the validated DVR volume')
            for directory in (root,self.ns['CFG'].get('photos'),self.ns['CFG'].get('videos')):
                if directory and Path(directory).exists():
                    original=Path(directory).stat()
                    if (info.st_dev,info.st_ino)==(original.st_dev,original.st_ino):
                        raise Busy('Playback cache aliases an originals directory')
            yield fd,info
        finally:os.close(fd)

    def free(self,root):return shutil.disk_usage(root).free

    def reclaim(self,root,required=0,receive=0,reserve=None,enforce_quota=True,emergency_archive=False):
        """LIBRARY_LOCK is held by callers; successful return is freshly measured."""
        if emergency_archive:
            if (type(required) is not int or not 0<required<=256*1024**2 or receive!=0
                    or enforce_quota is not False or reserve!=GIB):
                raise ValueError('Invalid emergency archive reservation')
            reserve=GIB
        else:reserve=max(2*GIB,int(reserve if reserve is not None else self.ns['CFG'].get('reserveBytes',2*GIB)))
        if any(type(value) is not int or value<0 for value in (required,receive)):
            raise ValueError('Invalid playback space requirement')
        try:protected=self.protections(root)
        except (OSError,sqlite3.Error,ValueError,TypeError) as error:
            raise Busy('Playback protection snapshot unavailable; generated files retained') from error
        with self.directory(root) as (fd,directory),self.lock:
            entries=[];used=0;now=time.time();mono=time.monotonic()
            with os.scandir(fd) as scan:
                for index,entry in enumerate(scan):
                    if index>=MAX_SCAN:raise Busy('Playback cache scan exceeds bounded pass')
                    info=entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):used+=info.st_size
                    if (not FINAL.fullmatch(entry.name) or not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                            or info.st_dev!=directory.st_dev):continue
                    entries.append((info.st_mtime,entry.name,info))
            reserved=sum(row['bytes'] for row in self.reservations.values())
            cache_reserved=sum(row['bytes'] for row in self.reservations.values() if row['cache'])
            need=reserve+required+receive+reserved
            removed=0;freed=0
            for modified,name,before in sorted(entries):
                if self.free(root)>=need and (not enforce_quota or used+receive+cache_reserved<=QUOTA):break
                if (mono-self.started<RANGE_GRACE or name in protected or self.pins.get(name,0)
                        or mono-self.last_use.get(name,float('-inf'))<RANGE_GRACE
                        or not 0<=now-modified or now-modified<MIN_AGE):continue
                if removed>=MAX_FILES:break
                if freed+before.st_size>MAX_RECLAIM:continue
                current=os.stat(name,dir_fd=fd,follow_symlinks=False)
                expected=(before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)
                if ((current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)!=expected
                        or not stat.S_ISREG(current.st_mode) or current.st_nlink!=1):continue
                # Pinned directory FD prevents redirecting unlink after mount/path handoff.
                live=self.path.stat()
                if (live.st_dev,live.st_ino)!=(directory.st_dev,directory.st_ino):raise Busy('Playback mount changed during cleanup')
                os.unlink(name,dir_fd=fd);removed+=1;freed+=before.st_size;used-=before.st_size
                self.last_use.pop(name,None)
            if removed:os.fsync(fd)
            available=self.free(root)
            self.last_status=dict(state='ready' if available>=need and (not enforce_quota or used+receive+cache_reserved<=QUOTA) else 'waiting',
                removedFiles=removed,removedBytes=freed,freeBytes=available,requiredFreeBytes=need,
                cacheBytes=used,cacheQuotaBytes=QUOTA)
            if available<need or enforce_quota and used+receive+cache_reserved>QUOTA:
                raise Busy('Waiting for playback/archive working space; active, recent and original files retained')
            return dict(self.last_status)

    @contextlib.contextmanager
    def reserve(self,path,size,*,archive=False,reserve=None,emergency_archive=False):
        if type(size) is not int or size<0:raise ValueError('Invalid cache receive size')
        token=None
        # Separate-volume/default installs retain their existing receive/archive
        # guards. They must not lose playback simply because reclaiming this cache
        # cannot help the DVR. Never attempt cross-volume eviction or relocation.
        with self.ns['LIBRARY_LOCK'],contextlib.ExitStack() as stack:
            try:root=stack.enter_context(self.ns['external'](require_reserve=False))
            except OSError:root=None
            same=(root is not None and self.path.is_dir()
                  and self.path.stat().st_dev==root.stat().st_dev==Path(path).parent.stat().st_dev)
            if emergency_archive and (not same or archive is not True or self.key(path) is not None
                                      or reserve!=GIB or not 0<size<=256*1024**2):
                raise Busy('Emergency archive requires its bounded validated recording volume')
            if emergency_archive:
                with self.lock:
                    if any(value.get('emergencyArchive') is True for value in self.reservations.values()):
                        raise Busy('One emergency archive is already using the working buffer')
            if same:
                cache=self.key(path) is not None
                self.reclaim(root,required=size if archive or not cache else 0,receive=size if cache else 0,
                             reserve=reserve,enforce_quota=cache and not archive,emergency_archive=emergency_archive)
                token=uuid.uuid4().hex
                with self.lock:self.reservations[token]={'bytes':size,'cache':cache,
                    'emergencyArchive':emergency_archive,'path':str(Path(path)),
                    'parentIdentity':(Path(path).parent.stat().st_dev,Path(path).parent.stat().st_ino)}
        try:yield
        finally:
            if token:
                with self.lock:self.reservations.pop(token,None)

    def emergency_receive(self,path,size):
        """A remote ZIP may use only the exact active emergency reservation."""
        if type(size) is not int or not 0<size<=256*1024**2:return False
        path=Path(path)
        with self.lock:
            matching=[row for row in self.reservations.values()
                      if row.get('emergencyArchive') is True and row.get('path')==str(path)]
            if len(matching)!=1:return False
            row=matching[0]
            if size>row['bytes'] or path.is_symlink():raise Busy('Emergency archive receive changed')
            parent=path.parent.stat()
            if row['parentIdentity']!=(parent.st_dev,parent.st_ino):raise Busy('Emergency archive directory changed')
            other=sum(value['bytes'] for value in self.reservations.values() if value is not row)
            if shutil.disk_usage(path.parent).free<GIB+size+other:
                raise Busy('Emergency archive working space changed; originals retained')
            return True


def writer(function):
    @functools.wraps(function)
    def wrapped(self,queued,*args,**kwargs):
        with get(self.ns).lease(Path(queued['target']),Path(queued['source'])):
            return function(self,queued,*args,**kwargs)
    return wrapped


def install(handler,ns):
    cache=get(ns);old_file=handler.file;old_video=handler.playable_video
    def file(self,path,*args,**kwargs):
        with cache.lease(path):return old_file(self,path,*args,**kwargs)
    def video(self,row,*args,**kwargs):
        _,_,source,target,_=self.video_cache(row)
        with cache.lease(source,target):return old_video(self,row,*args,**kwargs)
    handler.file=file;handler.playable_video=video
