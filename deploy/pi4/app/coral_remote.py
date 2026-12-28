"""Opt-in, exact-frame Coral RPC over a private Unix socket or forced SSH.

The camera-side watcher still owns its event/live files and sidecars. Only JPEG
bytes cross the transport; there are no remotely selected files, URLs or shell
commands. One broker interpreter serializes foreground/manual/background work.
"""
import argparse
import contextlib
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import queue
import re
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid

from PIL import Image
import media_orientation

VERSION = 1
MAX_INPUT = 16 * 1024**2
MAX_HEADER = 8192
MAX_REPLY = 512 * 1024
MAX_PIXELS = 16 * 1024**2
MAX_RETAINED = 64 * 1024**2
FOREGROUND_RESERVE = 16 * 1024**2
TIMEOUT = 30
CONFIG = Path('/etc/camera-coral-remote.json')
SOCKET = '/run/ccc-coral/inference.sock'
HASH = re.compile(r'[a-f0-9]{64}')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def finite(value, lower, upper):
    return type(value) in (int, float) and math.isfinite(value) and lower <= value <= upper


def exact(stream, size):
    result = bytearray()
    while len(result) < size:
        block = stream.read(min(65536, size-len(result)))
        if not block:raise OSError('Coral connection closed before a complete frame')
        result.extend(block)
    return bytes(result)


def read_header(stream):
    line = stream.readline(MAX_HEADER+1)
    if not line or len(line) > MAX_HEADER or not line.endswith(b'\n'):
        raise ValueError('Invalid Coral request header')
    value = json.loads(line)
    if not isinstance(value, dict):raise ValueError('Invalid Coral request')
    return value


def validate_request(value):
    if isinstance(value,dict) and value.get('health') is True:
        if (set(value)!={'version','requestId','sourceId','bytes','payloadSha256','health'}
                or type(value['version']) is not int or value['version']!=VERSION
                or not isinstance(value['requestId'],str) or not re.fullmatch(r'[a-f0-9]{32}',value['requestId'])
                or not isinstance(value['sourceId'],str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}',value['sourceId'])
                or type(value['bytes']) is not int or value['bytes']!=0
                or value['payloadSha256']!=hashlib.sha256(b'').hexdigest()):
            raise ValueError('Invalid Coral health request')
        return value
    keys = {'version','requestId','sourceId','bytes','payloadSha256','width','height','orientation','threshold','priority'}
    if (not isinstance(value, dict) or set(value) != keys
            or type(value['version']) is not int or value['version'] != VERSION):
        raise ValueError('Unsupported Coral request')
    if (not isinstance(value['requestId'],str) or not re.fullmatch(r'[a-f0-9]{32}', value['requestId'])
            or not isinstance(value['sourceId'],str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', value['sourceId'])
            or not isinstance(value['payloadSha256'],str) or not HASH.fullmatch(value['payloadSha256'])
            or type(value['bytes']) is not int or not 0 < value['bytes'] <= MAX_INPUT
            or type(value['priority']) is not int or value['priority'] not in (0,10,40)
            or not finite(value['threshold'], .45, 1)):
        raise ValueError('Invalid Coral request fields')
    if (any(type(value[k]) is not int or not 0 < value[k] <= 8192 for k in ('width','height'))
            or value['width']*value['height'] > MAX_PIXELS):
        raise ValueError('Unsupported Coral frame size')
    profile = value['orientation']
    if profile is not None and media_orientation.normalize(profile) != profile:
        raise ValueError('Invalid saved orientation')
    return value


def validate_image(header, blob):
    validate_request(header)
    if header.get('health'):
        if blob:raise ValueError('Unexpected health request payload')
        return
    if (len(blob) != header['bytes'] or hashlib.sha256(blob).hexdigest() != header['payloadSha256']
            or blob[:2] != b'\xff\xd8' or blob[-2:] != b'\xff\xd9'):
        raise ValueError('Coral source frame signature changed')
    with Image.open(BytesIO(blob)) as image:
        if image.format != 'JPEG' or image.size != (header['width'],header['height']):
            raise ValueError('Coral JPEG dimensions changed')
        image.verify()


def result_fields(result, request):
    """Validate normalized boxes and source/version markers before publishing."""
    if not isinstance(result, dict):raise ValueError('Invalid Coral result')
    allowed={'accelerator','model','threshold','analysisVersion','coordinateSpace','analyzedOrientation',
             'inputSha256','inferencePasses','inferenceMs','sourceWidth','sourceHeight','detections','rejectedDetections'}
    if set(result)-allowed:raise ValueError('Unexpected Coral result fields')
    if (result.get('accelerator') != 'coral' or result.get('model') != 'ssd-mobilenet-v2-coco'
            or type(result.get('analysisVersion')) is not int or result['analysisVersion'] != 2
            or result.get('coordinateSpace') != ('display' if request['orientation'] else 'sensor')
            or result.get('analyzedOrientation') != request['orientation']
            or not HASH.fullmatch(str(result.get('inputSha256','')))
            or not finite(result.get('threshold'), .45, 1)
            or abs(result['threshold']-request['threshold']) > .001
            or any(type(result.get(k)) is not int or not 0 < result[k] <= 12288 for k in ('sourceWidth','sourceHeight'))
            or type(result.get('inferencePasses')) is not int or not 1 <= result['inferencePasses'] <= 5
            or not finite(result.get('inferenceMs'),0,120000)):
        raise ValueError('Coral result does not match this frame/profile')
    rotation=(request['orientation'] or {}).get('cameraRotation',0)
    expected=(request['height'],request['width']) if rotation in (90,270) else (request['width'],request['height'])
    if rotation % 90 == 0 and (result['sourceWidth'],result['sourceHeight']) != expected:
        raise ValueError('Coral result dimensions do not match this frame/profile')
    for key in ('detections','rejectedDetections'):
        items = result.get(key, [])
        if not isinstance(items,list) or len(items)>512:raise ValueError('Oversized Coral result')
        for item in items:
            fields={'label','classId','confidence','boxNormalized'} if key=='detections' else {'label','confidence','boxNormalized','reason'}
            if (not isinstance(item,dict) or not isinstance(item.get('label'),str) or len(item['label'])>96
                    or set(item)!=fields
                    or not finite(item.get('confidence'),0,1)
                    or not isinstance(item.get('boxNormalized'),list) or len(item['boxNormalized']) != 4
                    or not all(finite(n,-4,4) for n in item['boxNormalized'])):
                raise ValueError('Invalid Coral detection')
            if key=='detections':
                if type(item.get('classId')) is not int or not 0<=item['classId']<=65535:
                    raise ValueError('Invalid Coral class identifier')
                x1,y1,x2,y2=item['boxNormalized']
                if not (0<=x1<x2<=1 and 0<=y1<y2<=1):raise ValueError('Invalid accepted detection box')
            elif not isinstance(item['reason'],str) or len(item['reason'])>120:
                raise ValueError('Invalid rejection reason')
    return result


def response(request, result=None, error=None):
    value = dict(version=VERSION, requestId=request['requestId'], payloadSha256=request['payloadSha256'],
                 sourceId=request['sourceId'], state='error' if error else 'complete')
    if error:value['error']=error
    else:value['result']=result
    data=canonical(value)+b'\n'
    if len(data)>MAX_REPLY:raise ValueError('Oversized Coral reply')
    return data


def parse_response(data, request):
    if not data or len(data)>MAX_REPLY:raise OSError('Remote Coral reply is incomplete or oversized')
    value=json.loads(data)
    if (not isinstance(value,dict) or type(value.get('version')) is not int or value.get('version')!=VERSION
            or any(value.get(k)!=request[k] for k in ('requestId','payloadSha256','sourceId'))):
        raise OSError('Remote Coral source identity did not match')
    if value.get('state') != 'complete':raise OSError('Remote Coral is busy or unavailable; source retained')
    if request.get('health'):
        result=value.get('result')
        if (not isinstance(result,dict) or set(result)!={'ready','hostname','model'}
                or type(result['ready']) is not bool
                or not isinstance(result['hostname'],str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,96}',result['hostname'])
                or result['model']!='ssd-mobilenet-v2-coco'):
            raise ValueError('Invalid Coral health reply')
        return result
    result=result_fields(value.get('result'),request)
    return result


def _private_file(path):
    value=Path(path)
    if not value.is_absolute() or value.is_symlink():raise ValueError('Coral transport file is not private')
    info=value.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0,os.geteuid()) or info.st_mode&0o077:
        raise ValueError('Coral transport file is not private')
    return str(value)


def load_config(path=CONFIG):
    path=Path(path)
    if not path.exists():return None
    if path.is_symlink() or not path.is_absolute():raise ValueError('Invalid Coral transport configuration')
    info=path.stat()
    if os.name!='nt' and (info.st_uid not in (0,os.geteuid()) or info.st_mode&0o022):
        raise ValueError('Coral transport configuration is not administrator controlled')
    if info.st_size>16384:raise ValueError('Oversized Coral transport configuration')
    config=json.loads(path.read_text())
    if (not isinstance(config,dict) or type(config.get('version')) is not int
            or config.get('version')!=VERSION or type(config.get('enabled')) is not bool):
        raise ValueError('Invalid Coral transport configuration')
    if not config['enabled']:return None
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}',str(config.get('sourceId',''))):
        raise ValueError('Invalid Coral source identity')
    if config.get('transport')=='unix':
        if config.get('socket')!=SOCKET:raise ValueError('Unsupported Coral socket')
    elif config.get('transport')=='ssh':
        host=config.get('host','')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,96}',str(host)) or host.startswith('-'):
            raise ValueError('Invalid enrolled Coral host')
        alternates=config.get('alternateHosts',[])
        if (not isinstance(alternates,list) or len(alternates)>3 or
                any(not isinstance(h,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,96}',h) or h.startswith('-') for h in alternates)):
            raise ValueError('Invalid enrolled Coral alternate hosts')
        if not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}',str(config.get('user',''))):
            raise ValueError('Invalid Coral account')
        if os.name!='nt':
            _private_file(config.get('identityFile',''))
            _private_file(config.get('knownHostsFile',''))
    else:raise ValueError('Unsupported Coral transport')
    return config


def ssh_command(config):
    multiplex=[];control=Path(config['identityFile']).parent
    if os.name!='nt' and control.is_dir() and not control.is_symlink():
        info=control.stat()
        if info.st_uid==os.geteuid() and not info.st_mode&0o077:
            multiplex=['-o','ControlMaster=auto','-o','ControlPersist=90','-o','ControlPath='+str(control/'coral-%C')]
    return ['/usr/bin/ssh','-T','-i',config['identityFile'],'-o','BatchMode=yes','-o','IdentitiesOnly=yes',*multiplex,
            '-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+config['knownHostsFile'],
            '-o','ConnectTimeout=8','-o','ConnectionAttempts=1','-o','ServerAliveInterval=5',
            '-o','ServerAliveCountMax=2','-o','IPQoS=none',config['user']+'@'+config['host'],'ccc-coral-inference']


def unix_call(packet, path=SOCKET):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(TIMEOUT);client.connect(path);client.sendall(packet);client.shutdown(socket.SHUT_WR)
        reply=bytearray()
        while True:
            block=client.recv(min(65536,MAX_REPLY+1-len(reply)))
            if not block:break
            reply.extend(block)
            if len(reply)>MAX_REPLY:raise OSError('Oversized Coral reply')
        return bytes(reply)


def ssh_call(packet, config):
    """Bound all pipes; no shell or unbounded communicate output allocation."""
    process=subprocess.Popen(ssh_command(config),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    output=bytearray();failure=[];done=threading.Event()
    def write():
        try:process.stdin.write(packet);process.stdin.close()
        except (OSError,ValueError):failure.append('write')
    def read():
        try:
            while True:
                block=process.stdout.read(65536)
                if not block:break
                if len(output)+len(block)>MAX_REPLY:
                    failure.append('oversize');process.kill();break
                output.extend(block)
        finally:done.set()
    writer=threading.Thread(target=write,daemon=True);reader=threading.Thread(target=read,daemon=True)
    writer.start();reader.start()
    try:
        if not done.wait(TIMEOUT):raise OSError('Remote Coral inference timed out')
        process.wait(timeout=2)
        if process.returncode or failure:raise OSError('Remote Coral connection failed')
        return bytes(output)
    finally:
        if process.poll() is None:process.kill();process.wait(timeout=2)
        if not process.stdin.closed:process.stdin.close()
        process.stdout.close();writer.join(timeout=1);reader.join(timeout=1)


class SshFailover:
    """Only administrator-enrolled, independently host-key-pinned interfaces."""
    def __init__(self,config):
        self.config=config;self.active=config['host'];self.last_primary=0.0

    def __call__(self,packet):
        hosts=list(dict.fromkeys([self.config['host'],*self.config.get('alternateHosts',[])]))
        now=time.monotonic()
        if self.active in hosts and now-self.last_primary<60:
            hosts=[self.active]+[h for h in hosts if h!=self.active]
        else:self.last_primary=now
        last=None
        for host in hosts:
            try:
                result=ssh_call(packet,dict(self.config,host=host));self.active=host;return result
            except OSError as error:last=error
        raise last or OSError('Coral interfaces unavailable')


class RemoteAnalyzer:
    def __init__(self, config, threshold=.45, call=None):
        self.config=config;self.threshold=max(.45,float(threshold));self.watchdog=None
        self.backend_hostname=config.get('host') if config['transport']=='ssh' else socket.gethostname()
        self.backend_available=False
        self.call=call or ((lambda p:unix_call(p,config['socket'])) if config['transport']=='unix' else SshFailover(config))

    def check_available(self):
        request=dict(version=VERSION,requestId=uuid.uuid4().hex,sourceId=self.config['sourceId'],
                     bytes=0,payloadSha256=hashlib.sha256(b'').hexdigest(),health=True)
        validate_request(request)
        try:
            result=parse_response(self.call(canonical(request)+b'\n'),request)
            self.backend_available=result['ready'];self.backend_hostname=result['hostname']
        except (OSError,ValueError,subprocess.SubprocessError):self.backend_available=False
        return self.backend_available

    def analyze(self, image_path, orientation=None):
        with Path(image_path).open('rb') as image:
            before=os.fstat(image.fileno())
            if before.st_size>MAX_INPUT:raise ValueError('Coral frame exceeds transport limit')
            blob=image.read(MAX_INPUT+1);after=os.fstat(image.fileno())
            if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                raise OSError('Camera frame changed while preparing inference')
        return self.analyze_bytes(blob,orientation)

    def analyze_bytes(self, blob, orientation=None):
        if not 0<len(blob)<=MAX_INPUT:raise ValueError('Coral frame exceeds transport limit')
        with Image.open(BytesIO(blob)) as image:
            width,height=image.size
        thread=threading.current_thread().name
        priority=10 if thread=='coral-on-demand' else 40 if thread=='coral-library-backfill' else 0
        request=dict(version=VERSION,requestId=uuid.uuid4().hex,sourceId=self.config['sourceId'],
                     bytes=len(blob),payloadSha256=hashlib.sha256(blob).hexdigest(),width=width,height=height,
                     orientation=media_orientation.normalize(orientation) if orientation else None,
                     threshold=self.threshold,priority=priority)
        validate_request(request)
        packet=canonical(request)+b'\n'+blob
        try:result=parse_response(self.call(packet),request)
        except Exception:
            self.backend_available=False
            raise
        self.backend_available=True
        return result


class Broker:
    def __init__(self, analyzer, clock=time.monotonic, depth=8):
        self.analyzer=analyzer;self.clock=clock;self.queue=queue.PriorityQueue(depth)
        self.serial=0;self.lock=threading.Lock();self.stop=threading.Event()
        self.available=True;self.retained_bytes=0
        self.worker=threading.Thread(target=self._run,daemon=True,name='coral-rpc-inference');self.worker.start()

    def submit(self, request, blob):
        validate_image(request,blob)
        if request.get('health'):
            return response(request,result=dict(ready=self.available,hostname=socket.gethostname(),model='ssd-mobilenet-v2-coco'))
        job=dict(request=request,blob=blob,deadline=self.clock()+TIMEOUT,event=threading.Event(),reply=None)
        with self.lock:
            self.serial+=1
            # Background/manual clients cannot consume the last two queue slots.
            # Once the current native invocation finishes, foreground is next.
            if request['priority']>0 and self.queue.qsize()>=max(0,self.queue.maxsize-2):
                return response(request,error='busy')
            limit=MAX_RETAINED-(FOREGROUND_RESERVE if request['priority']>0 else 0)
            if self.retained_bytes+len(blob)>limit:return response(request,error='busy')
            try:self.queue.put_nowait((request['priority'],self.serial,job))
            except queue.Full:return response(request,error='busy')
            self.retained_bytes+=len(blob)
        if not job['event'].wait(TIMEOUT):return response(request,error='timeout')
        return job['reply']

    def _run(self):
        while not self.stop.is_set():
            guard=getattr(self.analyzer,'watchdog',None)
            if guard:guard.beat()
            try:_,_,job=self.queue.get(timeout=.5)
            except queue.Empty:continue
            request=job['request'];old=self.analyzer.threshold;invoked=False
            try:
                if self.clock()>job['deadline']:raise TimeoutError()
                self.analyzer.threshold=request['threshold']
                invoked=True
                result=self.analyzer.analyze_bytes(job['blob'],orientation=request['orientation'])
                result_fields(result,request)
                job['reply']=response(request,result=result)
                self.available=True
            except Exception:
                if invoked:self.available=False
                job['reply']=response(request,error='unavailable')
            finally:
                self.analyzer.threshold=old
                with self.lock:self.retained_bytes-=len(job['blob'])
                job['event'].set();self.queue.task_done()


def bridge(path=SOCKET):
    if path!=SOCKET or os.environ.get('SSH_ORIGINAL_COMMAND','') not in ('','ccc-coral-inference'):
        raise ValueError('Unsupported Coral bridge command')
    header=validate_request(read_header(sys.stdin.buffer));blob=exact(sys.stdin.buffer,header['bytes'])
    validate_image(header,blob)
    reply=unix_call(canonical(header)+b'\n'+blob,path)
    parse_response(reply,header)
    sys.stdout.buffer.write(reply);sys.stdout.buffer.flush()


@contextlib.contextmanager
def server_lock(path=SOCKET):
    if path!=SOCKET:raise ValueError('Unsupported Coral socket')
    parent=Path(path).parent
    info=parent.stat()
    if parent.is_symlink() or info.st_uid not in (0,os.geteuid()) or info.st_mode&0o022:
        raise OSError('Coral runtime directory is not private')
    import fcntl
    fd=os.open(parent/'broker.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:
            raise OSError('Coral broker lock is not private')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        target=Path(path)
        if target.exists() or target.is_symlink():
            info=target.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=os.geteuid():
                raise OSError('Unexpected file at Coral socket path')
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:probe.connect(path)
                except ConnectionRefusedError:target.unlink()
                else:raise OSError('Another Coral broker is already listening')
        yield
    finally:os.close(fd)


def serve(analyzer, path=SOCKET):
    if path!=SOCKET:raise ValueError('Unsupported Coral socket')
    target=Path(path)
    broker=Broker(analyzer);slots=threading.BoundedSemaphore(8)
    def handle(client):
        try:
            client.settimeout(TIMEOUT)
            if hasattr(socket,'SO_PEERCRED'):
                _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                if uid not in (0,os.geteuid()):return
            with client.makefile('rb') as stream:
                request=validate_request(read_header(stream));blob=exact(stream,request['bytes'])
            client.sendall(broker.submit(request,blob))
        except (OSError,ValueError):pass
        finally:client.close();slots.release()
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
        server.bind(path);os.chmod(path,0o600);server.listen(12)
        try:
            while True:
                client,_=server.accept()
                if not slots.acquire(blocking=False):client.close();continue
                threading.Thread(target=handle,args=(client,),daemon=True).start()
        finally:broker.stop.set();target.unlink(missing_ok=True)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=('bridge','serve'))
    parser.add_argument('--model');parser.add_argument('--labels');args=parser.parse_args()
    if args.action=='bridge':return bridge()
    if not args.model or not args.labels:parser.error('serve requires model and labels')
    from coral_analyze import Analyzer
    from coral_health import WorkerWatchdog
    with server_lock():
        analyzer=Analyzer(args.model,args.labels,.45);analyzer.watchdog=WorkerWatchdog().start()
        serve(analyzer)


if __name__=='__main__':main()
