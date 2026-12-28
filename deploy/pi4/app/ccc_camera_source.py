"""Loopback-only, read-only finalized camera-spool export.

The existing central Library owns indexing, copies and retention. This adapter
only lists immutable source revisions and streams a checksum-verified original;
it starts no listener, capture, database, worker or deletion authority.
"""
import hashlib
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import stat
import threading
import time
from urllib.parse import parse_qs,urlsplit

PREFIX='/ccc-source'
MAX_FILE=8*1024**3
MAX_METADATA=256*1024
MAX_RECORDS=20000
PHOTO=re.compile(r'(?P<base>(?:event|history)-[0-9-]+)(?:\.(?:companion|analysis|companion\.analysis|view))?\.(?:jpg|json)$')
NAME=re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,179}$')
PHYSICAL=re.compile(r'[A-Za-z0-9_.:-]{1,96}$')
REVISION=re.compile(r'[a-f0-9]{64}$')
VIDEO_SUFFIXES=('.mkv','.mp4','.webm','.avi')


class RevisionChanged(OSError):pass


def archive_camera_identity(device_identity,physical_camera_id):
    node='device-'+hashlib.sha256(str(device_identity).strip().lower().encode()).hexdigest()[:12]
    return 'camera-'+hashlib.sha256((node+'\0'+physical_camera_id).encode()).hexdigest()[:24]


def loopback(address):
    try:
        value=ipaddress.ip_address(address)
        return bool(value.is_loopback or getattr(value,'ipv4_mapped',None) and value.ipv4_mapped.is_loopback)
    except ValueError:return False


def revision(info):return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)


class Source:
    def __init__(self,events,videos,device_identity,*,camera='da',clock=time.time,settle_seconds=5):
        if not re.fullmatch(r'[a-z0-9_-]{1,40}',camera):raise ValueError('Invalid source identity')
        if not isinstance(device_identity,str) or not device_identity.strip() or len(device_identity)>256:raise ValueError('Invalid device identity')
        self.roots={'photos':Path(events),'videos':Path(videos)}
        for path in self.roots.values():
            if not path.is_absolute() or path.is_symlink() or path.resolve()!=path:raise ValueError('Source roots must be fixed directories')
        self.device_identity=device_identity;self.camera=camera;self.clock=clock;self.settle_seconds=max(0,float(settle_seconds))
        self.lock=threading.RLock();self.files={};self.checked=0

    def _path(self,kind,name):
        if kind not in self.roots or not isinstance(name,str) or not NAME.fullmatch(name) or '..' in name:raise ValueError('Invalid source name')
        return self.roots[kind]/name

    def _open(self,kind,name):
        path=self._path(kind,name);root=self.roots[kind]
        if root.is_symlink() or root.resolve()!=root or path.is_symlink():raise OSError('Unsafe source path')
        flags=os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0)
        if os.open in os.supports_dir_fd:
            directory=os.open(root,flags|getattr(os,'O_DIRECTORY',0))
            try:fd=os.open(name,flags,dir_fd=directory)
            finally:os.close(directory)
        else:fd=os.open(path,flags)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=MAX_FILE:raise OSError('Source is not finalized media')
            return os.fdopen(fd,'rb'),info
        except BaseException:os.close(fd);raise

    def _info(self,kind,name):
        path=self._path(kind,name)
        if path.is_symlink():raise OSError('Unsafe source path')
        info=path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=MAX_FILE:raise OSError('Source is not finalized media')
        if self.clock()-info.st_mtime<self.settle_seconds:raise OSError('Source is still finalizing')
        return info

    def _video_name(self,name):
        return bool(NAME.fullmatch(name) and '..' not in name and name.endswith(VIDEO_SUFFIXES) and
                    not re.search(r'(?:^|[._-])(?:partial|incoming|tmp)(?:[._-]|$)',name,re.I))

    def _original(self,kind,name):
        if kind=='photos':
            match=PHOTO.fullmatch(name)
            return match.group('base')+'.jpg' if match else None
        if self._video_name(name):return name
        if name.endswith('.json') and NAME.fullmatch(name) and '..' not in name:
            base=name[:-5]
            for suffix in VIDEO_SUFFIXES:
                candidate=base+suffix
                if self._video_name(candidate):
                    try:self._info(kind,candidate);return candidate
                    except OSError:pass
        return None

    def _metadata(self,kind,name):
        try:
            with self._open(kind,name)[0] as stream:
                before=os.fstat(stream.fileno())
                if before.st_size>MAX_METADATA:return {}
                body=stream.read(MAX_METADATA+1)
                if revision(before)!=revision(os.fstat(stream.fileno())):return {}
            value=json.loads(body)
            return value if isinstance(value,dict) else {}
        except (OSError,ValueError,TypeError):return {}

    def _camera(self,kind,name,original):
        base=Path(original).stem
        candidates=[base+'.json']
        if kind=='photos' and '.companion' in name:candidates=[base+'.companion.json',base+'.json']
        if name.endswith('.json') and name not in candidates:candidates.append(name)
        for candidate in candidates:
            meta=self._metadata(kind,candidate)
            identity=str(meta.get('hardwareCameraId') or meta.get('cameraId') or '')
            if identity in ('','unknown','t-camera','companion-auto'):continue
            # A sidecar may already carry the central archive identity.
            if re.fullmatch(r'camera-[a-f0-9]{24}',identity):return identity
            if PHYSICAL.fullmatch(identity):return archive_camera_identity(self.device_identity,identity)
        return self.camera

    def scan(self,force=False):
        with self.lock:
            now=self.clock()
            if not force and self.checked and now-self.checked<5:return dict(self.files)
            found={};visited=0
            for kind,root in self.roots.items():
                if not root.exists():continue
                if root.is_symlink() or root.resolve()!=root or not root.is_dir():raise OSError('Unsafe source root')
                for path in root.iterdir():
                    visited+=1
                    if visited>MAX_RECORDS:raise OSError('Source spool exceeds the bounded scan limit')
                    name=path.name
                    try:
                        original=self._original(kind,name)
                        if not original:continue
                        self._info(kind,original);info=self._info(kind,name)
                        key=hashlib.sha256((kind+'/'+name+'/'+str(info.st_mtime_ns)).encode()).hexdigest()
                        found[key]={'id':key,'kind':kind,'name':name,'bytes':info.st_size,'mtime':info.st_mtime_ns,
                                    'epoch':info.st_mtime,'camera':self._camera(kind,name,original)}
                    except (OSError,ValueError):continue
            self.files=found;self.checked=now
            return dict(found)

    def manifest(self,cursor='',limit=150,recent=False):
        if cursor and not REVISION.fullmatch(cursor):raise ValueError('Invalid source cursor')
        if type(limit) is not int or not 1<=limit<=150:raise ValueError('Invalid manifest limit')
        files=self.scan();items=[dict(value) for key,value in sorted(files.items()) if key>cursor]
        if recent:items.sort(key=lambda item:(item['epoch'],item['id']),reverse=True)
        count=24 if recent else limit;batch=items[:count]
        return {'camera':self.camera,'items':batch,'next':batch[-1]['id'] if len(items)>count else None,'total':len(files)}

    def open_export(self,identity):
        if not isinstance(identity,str) or not REVISION.fullmatch(identity):raise ValueError('Invalid source identity')
        items=self.scan()
        if identity not in items:raise FileNotFoundError('Source revision is no longer available')
        item=items[identity];stream,info=self._open(item['kind'],item['name'])
        try:
            self._assert_revision(stream,item,info)
            digest=hashlib.sha256()
            for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
            self._assert_revision(stream,item,info);stream.seek(0)
            return stream,item,digest.hexdigest(),info
        except BaseException:stream.close();raise

    def _assert_revision(self,stream,item,expected):
        current=os.fstat(stream.fileno())
        path=self._info(item['kind'],item['name'])
        if current.st_size!=item['bytes'] or current.st_mtime_ns!=item['mtime'] or revision(current)!=revision(expected) or revision(path)!=revision(expected):
            raise RevisionChanged('Source changed; refresh its manifest')


def send_json(handler,code,payload):
    body=json.dumps(payload,separators=(',',':')).encode()
    handler.send_response(code);handler.send_header('Content-Type','application/json')
    handler.send_header('Content-Length',str(len(body)));handler.send_header('Cache-Control','no-store');handler.end_headers();handler.wfile.write(body)


def install(handler,events,videos,device_identity,*,camera='da'):
    source=Source(events,videos,device_identity,camera=camera)
    previous_get=handler.do_GET;previous_post=handler.do_POST
    def local_request(request):return loopback(request.client_address[0])
    def get(request):
        parsed=urlsplit(request.path)
        if not (parsed.path==PREFIX or parsed.path.startswith(PREFIX+'/')):return previous_get(request)
        if not local_request(request):return send_json(request,403,{'error':'Local archive reader required'})
        sent=False
        try:
            query=parse_qs(parsed.query,keep_blank_values=True)
            if any(len(values)!=1 for values in query.values()):raise ValueError('Duplicate source parameter')
            if parsed.path==PREFIX+'/storage/manifest':
                if set(query)-{'cursor','recent','limit'}:raise ValueError('Unknown manifest parameter')
                return send_json(request,200,source.manifest(query.get('cursor',[''])[0],int(query.get('limit',['150'])[0]),query.get('recent',['0'])[0]=='1'))
            if parsed.path!=PREFIX+'/storage/export':return send_json(request,404,{'error':'Unknown source route'})
            if set(query)!={'id'}:raise ValueError('A source identity is required')
            stream,item,checksum,info=source.open_export(query['id'][0])
            with stream:
                request.connection.settimeout(20)
                request.send_response(200);request.send_header('Content-Type',mimetypes.guess_type(item['name'])[0] or 'application/octet-stream')
                request.send_header('Content-Length',str(item['bytes']));request.send_header('X-Content-SHA256',checksum)
                request.send_header('Cache-Control','no-store');request.send_header('Connection','close');request.end_headers()
                sent=True
                request.close_connection=True
                remaining=item['bytes']
                while remaining:
                    block=stream.read(min(256*1024,remaining))
                    if not block:raise RevisionChanged('Incomplete source revision')
                    request.wfile.write(block);remaining-=len(block)
                source._assert_revision(stream,item,info)
            return
        except (BrokenPipeError,ConnectionResetError):request.close_connection=True
        except FileNotFoundError:
            if sent:request.close_connection=True;return
            return send_json(request,404,{'error':'Source revision is no longer available'})
        except RevisionChanged:
            # Headers may already have been sent; close so the central reader's
            # length/SHA checks reject a transfer changed by a concurrent writer.
            if sent:request.close_connection=True;return
            return send_json(request,409,{'error':'Source changed; refresh its manifest'})
        except (ValueError,TypeError):return send_json(request,400,{'error':'Invalid source request'})
        except OSError:
            if sent:request.close_connection=True;return
            return send_json(request,503,{'error':'Finalized source is temporarily unavailable'})
    def post(request):
        path=urlsplit(request.path).path
        if path==PREFIX or path.startswith(PREFIX+'/'):
            return send_json(request,405 if local_request(request) else 403,{'error':'Archive source is read only'})
        return previous_post(request)
    handler.do_GET=get;handler.do_POST=post
    return source
