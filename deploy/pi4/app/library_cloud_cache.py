"""Bounded, on-demand cloud retrieval. No provider access during Library search.

Only locally recorded, fully verified archive identities are readable. ZIP paths
are never extracted wholesale. Downloads, source hashes and archive hashes must
all match before a source is published to the existing video-worker queue.
"""
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path

import library_items
import lifecycle_archive as archive
import lifecycle_policy as policy

GiB = 1024**3
PLACEHOLDER = b'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360"><rect width="640" height="360" fill="#122b34"/><path d="M258 180a36 36 0 0 1 13-69 53 53 0 0 1 101 19 27 27 0 0 1 0 54H258" fill="none" stroke="#71dfc4" stroke-width="6"/><text x="320" y="243" text-anchor="middle" fill="#e4f3f2" font-family="sans-serif" font-size="20">Cloud archive</text><text x="320" y="276" text-anchor="middle" fill="#a9c8cf" font-family="sans-serif" font-size="15">Open to retrieve securely</text></svg>'


def safe_directory(root, name):
    target = root/'.lifecycle'
    if target.is_symlink():
        raise OSError('Unsafe cloud cache')
    target.mkdir(mode=0o750, exist_ok=True)
    target = target/name
    if target.is_symlink():
        raise OSError('Unsafe cloud cache')
    target.mkdir(mode=0o750, exist_ok=True)
    return target


class Cache:
    def __init__(self, ns, locations):
        self.ns = ns; self.locations = locations
        self.lock = threading.RLock(); self.slots = threading.BoundedSemaphore(2)
        self.jobs = {}; self.reservations = {}
        self.last_cleanup = 0

    def key(self, row):
        return policy.fingerprint([row['camera'], row['id'], row['sha']])

    def limits(self):
        cfg = self.ns['CFG']
        return (max(GiB, min(64*GiB, int(cfg.get('cloudCacheBytes',20*GiB)))),
                max(GiB,int(cfg.get('cloudCacheReserveBytes',2*GiB))))

    def directories(self, root):
        # external() yields a validated /proc/self/fd lease on Linux. That
        # descriptor closes when its context exits; queued playback must retain
        # the actual mounted path, never an expired (or later reused) fd number.
        root = root.resolve(strict=True)
        return safe_directory(root,'cloud-cache'), safe_directory(root,'cloud-posters')

    def directory(self, root, key):
        if not re.fullmatch('[a-f0-9]{64}',key):
            raise ValueError('Invalid cached revision')
        parent,_ = self.directories(root); target = parent/key
        if target.is_symlink():
            raise OSError('Unsafe cloud revision cache')
        target.mkdir(mode=0o750,exist_ok=True)
        return target

    def pinned(self):
        keys = {key for key,value in self.jobs.items() if value['state'] in ('retrieving','queued')}
        # Queued/running shared encoders retain their source lease even after a
        # preview closes. No whole-library downloads or analysis backfills.
        import library_workload
        pool = library_workload.POOL
        if pool:
            with pool.db() as db:
                for row in db.execute("SELECT source FROM jobs WHERE state IN ('queued','running')"):
                    parent = Path(row[0]).parent
                    if parent.parent.name == 'cloud-cache' and re.fullmatch('[a-f0-9]{64}',parent.name):
                        keys.add(parent.name)
        return keys

    def trim(self, root, required=0, keep=()):
        """Remove only this feature's validated generated cache files, not media."""
        parent,_ = self.directories(root); limit,reserve = self.limits()
        protected = self.pinned() | set(keep); entries=[]; used=0
        names = re.compile(r'^(?:source\.(?:jpg|jpeg|mkv|mp4|webm|avi)|archive\.zip(?:\.part)?|ready\.json|upright(?:\.tmp)?\.jpg|[a-f0-9]{64}(?:\.[a-f0-9]{20})?(?:\.fast|\.tmp)?\.mp4(?:\.[a-f0-9]+\.tmp)?)$')
        for directory in parent.iterdir():
            if directory.is_symlink() or not directory.is_dir() or not re.fullmatch('[a-f0-9]{64}',directory.name):
                continue
            files=list(directory.iterdir())
            if any(p.is_symlink() or not p.is_file() or not names.fullmatch(p.name) for p in files):
                # Unknown files are never removed. They still count against the quota.
                used += sum(p.stat().st_size for p in files if p.is_file() and not p.is_symlink())
                continue
            size=sum(p.stat().st_size for p in files);used+=size
            entries.append((directory.stat().st_mtime,directory,files,size))
        reserved=sum(self.reservations.values())
        for modified,directory,files,size in sorted(entries):
            if directory.name in protected:
                continue
            if used+required+reserved<=limit and time.time()-modified<1800 and shutil.disk_usage(root).free-required-reserved>=reserve:
                continue
            for path in files:
                path.unlink()
            directory.rmdir(); used-=size; self.jobs.pop(directory.name,None)
        if used+required+reserved>limit or shutil.disk_usage(root).free-required-reserved<reserve:
            raise OSError('Cloud playback cache is full or the DVR safety reserve is needed. Close other cloud previews and retry; cloud originals are unchanged.')

    def reserve_result(self, target, size, token):
        target=Path(target)
        if target.parent.parent.name!='cloud-cache':
            return
        with self.lock, self.ns['external'](require_reserve=False) as root:
            expected=self.directory(root,target.parent.name)
            if expected != target.parent:
                raise OSError('Unrecognized cloud playback cache')
            self.trim(root,size,keep=(target.parent.name,))
            self.reservations[token]=size

    def release_result(self, token):
        with self.lock:
            self.reservations.pop(token,None)

    def housekeeping(self):
        if time.monotonic()-self.last_cleanup<60 or not self.lock.acquire(blocking=False):return
        try:
            with self.ns['external'](require_reserve=False) as root:self.trim(root)
            self.last_cleanup=time.monotonic()
        except OSError:
            pass
        finally:
            self.lock.release()

    def source(self, row):
        key=self.key(row)
        with self.lock:
            job=self.jobs.get(key)
            if not job or job['state']!='ready':
                raise OSError('Cloud archive is not cached yet')
            path=Path(job['source'])
            with self.ns['external'](require_reserve=False) as root:
                expected=self.directory(root,key)
                if path.parent!=expected or path.is_symlink() or not path.is_file() or path.stat().st_size!=row['bytes']:
                    self.jobs.pop(key,None);raise OSError('Temporary cloud copy expired; retrieve it again')
                os.utime(path.parent,None)
            return path

    def prepare(self, row, start=True):
        key=self.key(row)
        with self.lock:
            job=self.jobs.get(key)
            if job and job['state']=='ready':
                try:
                    self.source(row);return dict(state='ready',cached=True),200
                except OSError:
                    job=None
            if job and (job['state'] in ('queued','retrieving') or time.time()-job['updated']<15):
                return {k:v for k,v in job.items() if k not in ('source',)}, 503 if job['state']=='error' else 202
            if not start:
                return dict(state='idle',message='Open this cloud recording to retrieve it.'),200
            if not self.slots.acquire(blocking=False):
                return dict(state='busy',message='Two cloud recordings are being retrieved. Waiting for a slot…',retryAfter=2),202
            if len(self.jobs)>64:
                for old in list(self.jobs):
                    if self.jobs[old]['state'] not in ('queued','retrieving'):
                        self.jobs.pop(old)
                    if len(self.jobs)<48:
                        break
            self.jobs[key]=dict(state='queued',message='Queued for secure cloud retrieval…',receivedBytes=0,updated=time.time())
        threading.Thread(target=self.retrieve,args=(dict(row),),daemon=True,name='cloud-library-retrieve').start()
        return dict(state='queued',message='Retrieving your cloud recording; the original remains in cloud storage.',retryAfter=1),202

    def retrieve(self,row):
        key=self.key(row);process=None;timer=None;directory=None
        try:
            with self.ns['database']() as db:
                record=self.locations.cloud(db,row)
            if not record:
                raise OSError('No verified cloud location is recorded for this revision')
            payload=json.loads(record['payload']);receipt=payload['receipt'];destination=archive.destination(payload['destination'])
            relative=receipt['path']
            archive.folder(relative)
            if not relative.endswith('.zip') or not 0<row['bytes']<=8*GiB or not 0<receipt['bytes']<=9*GiB:
                raise OSError('This archive exceeds the bounded cloud retrieval limit')
            with self.ns['external'](require_reserve=False) as root:
                with self.lock:
                    directory=self.directory(root,key)
                source=directory/('source.'+Path(row['name']).suffix.lstrip('.').lower())
                # Cache reuse after restart still verifies the entire source once.
                if source.is_file() and not source.is_symlink() and source.stat().st_size==row['bytes'] and archive.sha(source)==row['sha']:
                    with self.lock:self.trim(root,keep=(key,))
                    self.publish(row,source);return
                if source.is_symlink():raise OSError('Unsafe temporary cloud source')
                source.unlink(missing_ok=True)
                with self.lock:
                    self.trim(root,row['bytes']+receipt['bytes']+64*1024**2,keep=(key,))
                    self.reservations['fetch:'+key]=row['bytes']+receipt['bytes']+64*1024**2
                target=destination['remote']+':'+destination['folder']+'/'+relative
                rate=max(1,min(100,self.ns['library_lifecycle'].settings()[0]['uploadMiB']))
                with self.lock:
                    self.jobs[key]=dict(state='retrieving',message='Downloading and verifying cloud archive…',receivedBytes=0,totalBytes=receipt['bytes'],updated=time.time())
                process=subprocess.Popen(archive.command('cat',target,'--bwlimit',str(rate)+'M'),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=archive.environment())
                timer=threading.Timer(min(14400,max(180,receipt['bytes']/(rate*1024**2)*3+120)),process.kill);timer.daemon=True;timer.start()
                temporary=directory/'archive.zip.part'
                if temporary.is_symlink():
                    raise OSError('Unsafe temporary cloud download')
                digest=hashlib.sha256();count=0
                with temporary.open('wb') as output:
                    while True:
                        chunk=process.stdout.read(1024*1024)
                        if not chunk:break
                        count+=len(chunk)
                        if count>receipt['bytes']:
                            raise OSError('Cloud archive size changed')
                        output.write(chunk);digest.update(chunk)
                        with self.lock:
                            self.jobs[key].update(receivedBytes=count,updated=time.time())
                    output.flush();os.fsync(output.fileno())
                process.wait(timeout=5)
                if process.returncode or count!=receipt['bytes'] or digest.hexdigest()!=receipt['sha']:
                    raise OSError('Cloud download failed checksum verification')
                with zipfile.ZipFile(temporary) as zipped:
                    member=zipped.getinfo(row['name'])
                    if member.filename!=row['name'] or '/' in member.filename or '\\' in member.filename or member.file_size!=row['bytes'] or member.flag_bits&1:
                        raise OSError('Cloud archive does not contain the exact expected original')
                    if source.is_symlink():
                        raise OSError('Unsafe temporary cloud source')
                    digest=hashlib.sha256();count=0
                    with zipped.open(member) as contents,source.open('wb') as output:
                        for chunk in iter(lambda:contents.read(1024*1024),b''):
                            count+=len(chunk)
                            if count>row['bytes']:
                                raise OSError('Cloud member size mismatch')
                            digest.update(chunk);output.write(chunk)
                        output.flush();os.fsync(output.fileno())
                    if count!=row['bytes'] or digest.hexdigest()!=row['sha']:
                        source.unlink();raise OSError('Cloud original failed checksum verification')
                temporary.unlink()
                os.utime(source,ns=(int(row['mtime']),int(row['mtime'])))
                self.release_result('fetch:'+key)
                self.publish(row,source)
                self.poster(row,source)
        except Exception as error:
            # Provider errors intentionally omit stderr, tokens and private URLs.
            message=str(error) if isinstance(error,OSError) else 'Cloud account, archive or metadata is unavailable'
            with self.lock:
                self.jobs[key]=dict(state='error',message=message[:200]+'. Cloud original unchanged; retry without refreshing.',updated=time.time())
        finally:
            self.release_result('fetch:'+key)
            if timer:timer.cancel()
            if process:
                if process.poll() is None:
                    process.kill();process.wait(timeout=5)
                if process.stdout:process.stdout.close()
            if directory:
                partial=directory/'archive.zip.part'
                if partial.is_file() and not partial.is_symlink():partial.unlink(missing_ok=True)
            self.slots.release()

    def publish(self,row,source):
        self.properties(row,source)
        with self.lock:
            self.jobs[self.key(row)]=dict(state='ready',source=str(source),message='Verified temporary cloud copy ready.',updated=time.time())

    def properties(self,row,source):
        try:
            if row['kind']=='photos':
                from PIL import Image
                with Image.open(source) as image:
                    facts=dict(available=True,width=image.width,height=image.height,container='jpeg_pipe',videoCodec='mjpeg')
            else:
                def number(value):
                    try:
                        result=float(value)
                        return result if math.isfinite(result) and result>=0 else 0
                    except (ValueError,TypeError):return 0
                run=subprocess.run(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(source)],capture_output=True,timeout=8)
                if run.returncode or len(run.stdout)>1024**2:return
                raw=json.loads(run.stdout);video=next((s for s in raw.get('streams',[]) if s.get('codec_type')=='video'),{});audio=next((s for s in raw.get('streams',[]) if s.get('codec_type')=='audio'),{})
                rate=str(video.get('avg_frame_rate','0/1')).split('/');fps=number(rate[0])/number(rate[1]) if len(rate)==2 and number(rate[1]) else 0
                facts=dict(available=True,width=video.get('width'),height=video.get('height'),fps=fps,durationSeconds=number(raw.get('format',{}).get('duration')),
                    bitRate=number(raw.get('format',{}).get('bit_rate')),container=raw.get('format',{}).get('format_name'),videoCodec=video.get('codec_name'),audioCodec=audio.get('codec_name'),audioChannels=audio.get('channels'))
            record=None
            with self.ns['database']() as db:
                record=self.locations.cloud(db,row)
                if record:
                    payload=json.loads(record['payload']);payload['properties']=facts
                    db.execute('UPDATE library_cloud_copies SET payload=? WHERE seq=?',(policy.canonical(payload),record['seq']))
            # Optional scheduling hints must never roll back valid Properties.
            if record and row['kind']=='videos' and 'Handler' in self.ns:
                profile=self.locations.orientation(record)
                probe_key=self.ns['Handler'].orientation_key(None,row,profile)
                directory=self.ns['BASE']/'workload-probes';directory.mkdir(mode=0o750,parents=True,exist_ok=True)
                stamp=directory/(probe_key+'.json')
                if not stamp.is_symlink():
                    stamp.write_text(json.dumps(dict(width=facts['width'] or 0,height=facts['height'] or 0,
                        duration=facts['durationSeconds'],fps=facts['fps'])))
        except (OSError,ValueError,subprocess.SubprocessError):
            pass

    def poster(self,row,source):
        with self.ns['database']() as db:
            record=self.locations.cloud(db,row)
        if not record:return
        profile=self.locations.orientation(record)
        with self.ns['external'](require_reserve=False) as root:
            _,posters=self.directories(root);key=self.key(row);target=posters/(key+'.jpg');temporary=posters/(key+'.tmp.jpg')
            if target.is_symlink() or temporary.is_symlink():return
            if target.is_file():return
            try:
                filters=(self.ns['media_orientation'].video_filters(profile)+',' if profile.get('available') else '')+'scale=640:360:force_original_aspect_ratio=decrease'
                run=subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-threads','1','-filter_threads','1','-i',str(source),'-frames:v','1','-vf',filters,'-threads','1','-q:v','5',str(temporary)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=12)
                if run.returncode==0 and temporary.is_file() and 0<temporary.stat().st_size<=2*1024**2:
                    os.replace(temporary,target)
                # A 256-MiB LRU bounds even the permanent thumbnail footprint.
                files=[p for p in posters.glob('*.jpg') if re.fullmatch('[a-f0-9]{64}\\.jpg',p.name) and not p.is_symlink()]
                total=sum(p.stat().st_size for p in files)
                for p in sorted(files,key=lambda p:p.stat().st_mtime):
                    if total<=256*1024**2:break
                    total-=p.stat().st_size;p.unlink()
            finally:
                temporary.unlink(missing_ok=True)

    def install_handler(self, handler, old_get, old_post):
        ns=self.ns; old_row=handler.indexed_row;old_path=handler.indexed_path;old_orientation=handler.orientation;old_video=handler.video_cache;old_photo=handler.oriented_photo
        def indexed_row(request,q):
            if not ns['CFG'].get('central') or not self.locations.ready.is_set():return old_row(request,q)
            from library_locations import get_row
            with ns['database']() as db:return get_row(db,q.get('camera',[''])[0],q.get('id',[''])[0],q.get('sha',[''])[0])
        def cloud(row):return isinstance(row,dict) and row.get('_cloud') is True
        handler.indexed_row=indexed_row
        handler.indexed_path=lambda request,row:self.source(row) if cloud(row) else old_path(request,row)
        handler.orientation=lambda request,row:self.locations.orientation(row) if cloud(row) else old_orientation(request,row)
        def video_cache(request,row):
            if not cloud(row):return old_video(request,row)
            source=self.source(row);profile=request.orientation(row);key=request.orientation_key(row,profile)
            return profile,key,source,source.parent/(key+'.mp4'),source.parent/(key+'.tmp.mp4')
        handler.video_cache=video_cache
        def photo(request,row):
            if not cloud(row):return old_photo(request,row)
            source=self.source(row);profile=request.orientation(row)
            if not profile.get('available') or not ns['media_orientation'].active(profile):return source
            target=source.parent/'upright.jpg'
            with request.media_lock('cloud-photo:'+self.key(row)):
                if not target.is_file():
                    temporary=source.parent/'upright.tmp.jpg';token='photo:'+self.key(row)
                    self.reserve_result(target,256*1024**2,token)
                    try:
                        if target.is_symlink() or temporary.is_symlink():raise OSError('Unsafe cloud photo cache')
                        ns['media_orientation'].image(source,temporary,profile)
                        os.replace(temporary,target)
                    finally:
                        temporary.unlink(missing_ok=True);self.release_result(token)
            return target
        handler.oriented_photo=photo
        def parse(request):
            p=urllib.parse.urlsplit(request.path);prefix=ns['CFG'].get('publicPath','')
            return p.path[len(prefix):] if prefix and p.path.startswith(prefix+'/') else p.path,urllib.parse.parse_qs(p.query)
        def get(request):
            path,q=parse(request)
            if not ns['CFG'].get('central') or not self.locations.ready.is_set():return old_get(request)
            try:
                if path=='/list' and q.get('id'):
                    row=indexed_row(request,q)
                    if row and cloud(row):
                        with ns['database']() as db:item=ns['decorate_item'](db,row,include_legacy=False,minimum_confidence=max(.45,float(q.get('confidence',['45'])[0])/100))
                        return request.json(dict(items=[item],total=1,offset=0,exact=True))
                if path not in ('/cloud/prepare','/thumbnail','/play','/media','/library/item','/analysis'):
                    return old_get(request)
                row=indexed_row(request,q)
                if not row or not cloud(row):return old_get(request)
                if path=='/cloud/prepare':
                    data,code=self.prepare(row,start=q.get('start',['1'])[0]=='1');return request.json(data,code)
                if path=='/thumbnail':
                    with ns['external'](require_reserve=False) as root:
                        _,posters=self.directories(root);target=posters/(self.key(row)+'.jpg')
                        if target.is_file() and not target.is_symlink():return request.file(target,content_type='image/jpeg')
                    request.send_response(200);request.send_header('Content-Type','image/svg+xml');request.send_header('Content-Length',str(len(PLACEHOLDER)));request.send_header('Cache-Control','no-store');request.end_headers();request.wfile.write(PLACEHOLDER);return
                if path=='/library/item':
                    properties=json.loads(row['payload']).get('properties') or {}
                    return request.json(dict(properties,camera=row['camera'],id=row['id'],sha=row['sha'],bytes=row['bytes'],name=row['name'],kind=row['kind'],
                        available=bool(properties.get('available')),note='Cloud archive metadata. Open media to retrieve missing technical properties.'))
                if path=='/analysis':return request.json(dict(state='complete' if json.loads(row['analysis'] or '{}') else 'idle',message='Saved cloud analysis; restore a DVR original to request fresh Coral analysis.',canRun=False))
                result,code=self.prepare(row,start=q.get('status',['0'])[0]!='1')
                if result['state']!='ready':return request.json(result,code)
                if path=='/media':return request.file(self.source(row),q.get('download',['0'])[0]=='1',download_name=row['name'])
                return old_get(request)
            except (OSError,ValueError,KeyError,sqlite3.Error):
                return request.json(dict(state='error',message='Cloud archive is unavailable or could not be verified. Your cloud original is unchanged; retry shortly.'),503)
        def post(request):
            path,q=parse(request)
            # Existing Coral POST has no query; never allow cloud-only requests
            # to be misdirected to a newer local revision with the same ID.
            if path=='/analysis' and q.get('sha'):
                row=indexed_row(request,q)
                if row and cloud(row):return request.json({'error':'This is a cloud-only archive. Saved overlays remain available; restore a DVR original before reanalysis.'},409)
            return old_post(request)
        handler.do_GET=get;handler.do_POST=post
