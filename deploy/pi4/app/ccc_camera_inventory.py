"""Passive CSI/USB camera inventory for a coordinator which is also camera-capable.

This service lists hardware. It never opens a live capture, selects a camera,
changes firmware or creates recording state. Each hardware scan runs in a
bounded child process so a driver/tool hang cannot block the coordinator.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

OUTPUT=Path('/run/ccc-camera-inventory/catalog.json')
MAX_BYTES=256*1024
MAX_AGE=90
INTERNAL_NAMES=('rp1-cfe-','rpi-hevc-dec','pispbe','bcm2835-codec','bcm2835-isp','rpivid','unicam','codec','isp input','isp output')
TOOLS=('rpicam-hello','rpicam-still','libcamera-hello','v4l2-ctl','udevadm')


def opaque_identity(machine_id):
    material=str(machine_id).strip()
    if not material or len(material)>256:raise ValueError('Stable host identity unavailable')
    return 'camera-host-'+hashlib.sha256(('ccc-camera-host-v1\0'+material).encode()).hexdigest()[:24]


def bounded_text(value,limit=512):
    return str(value or '')[:limit]


def number(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def hardware_camera(camera):
    if not isinstance(camera,dict) or camera.get('backend') not in ('libcamera','v4l2'):return False
    if not isinstance(camera.get('id'),str) or not camera['id'] or len(camera['id'])>96:return False
    if camera['backend']=='libcamera':return True
    identity=' '.join(str(camera.get(k,'')) for k in ('driver','model','label')).lower()
    return not any(name in identity for name in INTERNAL_NAMES)


def clean_camera(camera):
    result={key:bounded_text(camera.get(key),512) for key in ('id','backend','kind','label','model','device','driver','bus')}
    result['connected']=True
    result['captureEnabled']=False
    result['modes']=[]
    for mode in camera.get('modes',[])[:128]:
        if not isinstance(mode,dict):continue
        width,height,fps=mode.get('width'),mode.get('height'),mode.get('fps',0)
        if not all(number(n) for n in (width,height,fps)) or not(0<width<=32768 and 0<height<=32768 and 0<=fps<=10000):continue
        result['modes'].append({'width':int(width),'height':int(height),'fps':float(fps),'pixelFormat':bounded_text(mode.get('pixelFormat'),32)})
    result['formats']=[bounded_text(fmt,32) for fmt in camera.get('formats',[])[:32] if isinstance(fmt,str)]
    return result


def snapshot(catalog,device_id,label='DA',now=None,tools=None):
    if not isinstance(catalog,dict) or not isinstance(catalog.get('cameras'),list):raise ValueError('Invalid hardware inventory')
    cameras=[clean_camera(c) for c in catalog['cameras'][:64] if hardware_camera(c)]
    selected=(catalog.get('selected') or {}).get('id')
    boot=catalog.get('bootConfig') or {}
    if not isinstance(boot,dict):raise ValueError('Invalid boot camera information')
    clean_boot={'autoDetect':boot.get('autoDetect') if isinstance(boot.get('autoDetect'),bool) else None}
    for key in ('activeCameraOverlay','activeCameraLabel'):clean_boot[key]=bounded_text(boot.get(key),160)
    for key in ('cameraOverlays','activeCameraLabels'):
        clean_boot[key]=[bounded_text(v,160) for v in boot.get(key,[])[:16] if isinstance(v,str)]
    return {'version':1,'status':'ready','sampleEpoch':time.time() if now is None else now,
            'deviceId':device_id,'label':bounded_text(label,80),'cameras':cameras,
            'selected':None,'suggestedCameraId':selected if selected in {c['id'] for c in cameras} else None,
            'captureEnabled':False,'bootConfig':clean_boot,'detectionHint':bounded_text(catalog.get('detectionHint'),1024),
            'toolsAvailable':{name:bool((tools or {}).get(name)) for name in TOOLS},'error':'','stale':False}


def failed_snapshot(previous,error,device_id,label='DA',now=None):
    result=dict(previous) if isinstance(previous,dict) else snapshot({'cameras':[]},device_id,label,now=now)
    if not previous:result['sampleEpoch']=None
    result.update(status='error',error=bounded_text(error,512),attemptEpoch=time.time() if now is None else now,stale=True,captureEnabled=False)
    result['toolsAvailable']={name:bool(shutil.which(name)) for name in TOOLS}
    return result


def unavailable(reason):
    return {'version':1,'status':'unavailable','sampleEpoch':None,'cameras':[],'captureEnabled':False,'stale':True,'error':reason}


def validate_snapshot(value,now=None):
    if not isinstance(value,dict) or value.get('version')!=1 or value.get('captureEnabled') is not False:raise ValueError('Invalid inventory header')
    if value.get('status') not in ('ready','error'):raise ValueError('Invalid inventory status')
    if not isinstance(value.get('cameras'),list) or len(value['cameras'])>64:raise ValueError('Invalid camera list')
    if any(not hardware_camera(camera) or not isinstance(camera.get('modes'),list) or len(camera['modes'])>128 or not isinstance(camera.get('formats',[]),list) for camera in value['cameras']):raise ValueError('Invalid camera record')
    if not isinstance(value.get('toolsAvailable',{}),dict):raise ValueError('Invalid discovery tools')
    if not isinstance(value.get('deviceId'),str) or not re.fullmatch(r'camera-host-[a-f0-9]{24}',value['deviceId']):raise ValueError('Invalid host identity')
    epoch=value.get('sampleEpoch');now=time.time() if now is None else now
    if epoch is not None and (not number(epoch) or epoch<0 or epoch>now+30):raise ValueError('Invalid sample time')
    result=dict(value)
    # Rebuild the public projection so even a corrupted valid-JSON file cannot
    # introduce unbounded labels, unexpected fields or raw host identifiers.
    projection=snapshot({'cameras':value['cameras'],'bootConfig':value.get('bootConfig',{}),'detectionHint':value.get('detectionHint','')},value['deviceId'],value.get('label','DA'),now=epoch,tools=value.get('toolsAvailable',{}))
    projection.update(status=value['status'],sampleEpoch=epoch,error=bounded_text(value.get('error'),512),suggestedCameraId=value.get('suggestedCameraId') if value.get('suggestedCameraId') in {c['id'] for c in projection['cameras']} else None)
    result=projection
    result['sampleAgeSeconds']=round(max(0,now-epoch),1) if epoch is not None else None
    result['stale']=value.get('status')!='ready' or epoch is None or now-epoch>MAX_AGE
    return result


def read_snapshot(path=OUTPUT,now=None):
    """Read only a bounded regular non-symlink snapshot; stale data stays honest."""
    try:
        # O_NONBLOCK makes replacement with a FIFO fail the fstat check
        # immediately instead of blocking the coordinator's sampler thread.
        fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0))
        try:
            info=os.fstat(fd)
            if Path(path).is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_size>MAX_BYTES:raise ValueError('Invalid inventory file')
            with os.fdopen(os.dup(fd),'rb') as stream:body=stream.read(MAX_BYTES+1)
            if len(body)>MAX_BYTES:raise ValueError('Inventory too large')
            return validate_snapshot(json.loads(body),now=now)
        finally:os.close(fd)
    except FileNotFoundError:return unavailable('Camera discovery is starting or not installed')
    except (OSError,ValueError,TypeError,AttributeError):return unavailable('Camera discovery snapshot is unavailable or invalid')


def atomic_write(path,payload):
    path=Path(path)
    if not path.is_absolute() or path.parent.is_symlink() or path.is_symlink():raise ValueError('Unsafe inventory output')
    for parent in path.parents:
        if parent.is_symlink():raise ValueError('Symlink inventory parent')
    body=(json.dumps(payload,separators=(',',':'),allow_nan=False)+'\n').encode()
    if len(body)>MAX_BYTES:raise ValueError('Inventory too large')
    fd,temporary=tempfile.mkstemp(prefix='.catalog-',dir=path.parent)
    try:
        if hasattr(os,'fchmod'):os.fchmod(fd,0o644)
        else:os.chmod(temporary,0o644)
        with os.fdopen(fd,'wb') as stream:stream.write(body);stream.flush();os.fsync(stream.fileno())
        if path.is_symlink():raise ValueError('Symlink inventory output')
        os.replace(temporary,path)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)


def topology_signature(dev=Path('/dev')):
    records=[]
    for pattern in ('video[0-9]*','media[0-9]*','v4l/by-id/*'):
        for path in dev.glob(pattern):
            try:
                info=path.lstat();records.append((str(path),info.st_ino,getattr(info,'st_rdev',0),info.st_ctime_ns,os.readlink(path) if path.is_symlink() else ''))
            except OSError:continue
    return tuple(sorted(records))


def scan_hardware(device_id,label):
    # -I does not add the script folder. The directory is administrator-owned.
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    import camera_catalog as catalog
    catalog.INTERNAL_VIDEO_NAMES=tuple(dict.fromkeys(catalog.INTERNAL_VIDEO_NAMES+INTERNAL_NAMES))
    tools={name:bool(shutil.which(name)) for name in TOOLS}
    errors=[]
    def command(arguments,timeout=8):
        try:
            result=subprocess.run(arguments,capture_output=True,text=True,timeout=timeout,check=False)
            output=(result.stdout or '')+(result.stderr or '')
            if result.returncode and Path(arguments[0]).name in ('rpicam-hello','rpicam-still','libcamera-hello'):
                errors.append('CSI discovery command failed; check camera-tool and device permissions')
            if result.returncode and 'Permission denied' in output:errors.append('Camera device access denied')
            return output
        except subprocess.TimeoutExpired:raise RuntimeError('Hardware discovery command timed out')
        except OSError:raise RuntimeError('Hardware discovery tool could not run')
    catalog._run=command
    # Selection is read-only here: no call to save_selection or capture code.
    result=snapshot(catalog.selection(force=True),device_id,label,tools=tools)
    if errors:raise RuntimeError('; '.join(dict.fromkeys(errors)))
    if not any(tools[name] for name in ('rpicam-hello','rpicam-still','libcamera-hello','v4l2-ctl')):
        raise RuntimeError('No CSI or USB camera discovery tools are available')
    return result


def run_worker(device_id,label,timeout=20):
    args=[sys.executable,'-I',str(Path(__file__).resolve()),'--scan','--device-id',device_id,'--label',label]
    options={'start_new_session':True} if os.name=='posix' else {}
    process=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,**options)
    try:
        output,_=process.communicate(timeout=timeout)
        if process.returncode:raise RuntimeError('Camera discovery worker failed; check its tools and device permissions')
        if len(output)>MAX_BYTES:raise RuntimeError('Camera discovery output exceeded its limit')
        result=validate_snapshot(json.loads(output))
        if result.get('status')!='ready':raise RuntimeError(result.get('error') or 'Camera discovery failed')
        return result
    except subprocess.TimeoutExpired:
        try:
            if os.name=='posix':os.killpg(process.pid,signal.SIGKILL)
            else:process.kill()
        except ProcessLookupError:pass
        process.communicate()
        raise RuntimeError('Camera discovery exceeded its 20-second safety limit')


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--scan',action='store_true');parser.add_argument('--device-id');parser.add_argument('--label',default=os.environ.get('CCC_CAMERA_LABEL','DA'))
    parser.add_argument('--interval',type=int,default=30);args=parser.parse_args()
    device_id=args.device_id or opaque_identity(Path('/etc/machine-id').read_text())
    if args.scan:
        try:result=scan_hardware(device_id,args.label)
        except Exception as error:result=failed_snapshot(None,str(error),device_id,args.label)
        print(json.dumps(result,separators=(',',':'),allow_nan=False));return
    interval=max(10,min(300,args.interval));previous=None;last_scan=0;topology=None
    while True:
        current=topology_signature();now=time.monotonic()
        if current!=topology or now-last_scan>=interval:
            topology=current;last_scan=now
            try:
                previous=run_worker(device_id,args.label)
                payload=previous
            except Exception as error:payload=failed_snapshot(previous,str(error),device_id,args.label)
            atomic_write(OUTPUT,payload)
        time.sleep(2)


if __name__=='__main__':main()
