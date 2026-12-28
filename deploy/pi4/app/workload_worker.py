"""Unprivileged, forced-SSH media worker. No arbitrary commands, paths or URLs."""
try:
    import fcntl
except ImportError:  # Pure validators/commands remain testable on Windows.
    fcntl = None
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

import media_orientation
import background_guard

VERSION = 1
CONFIG = Path('/etc/camera-workload-worker.json')
HEX = re.compile(r'^[a-f0-9]{64}$')
MAX_BYTES = 8 * 1024**3


def job_key(job):
    value = {key: job[key] for key in ('sha', 'relativePath', 'tier', 'orientation')}
    value['version'] = VERSION
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def validate(job):
    keys = {'key', 'sha', 'bytes', 'name', 'mtime', 'tier', 'orientation', 'width', 'height', 'duration', 'fps', 'relativePath'}
    if not isinstance(job, dict) or set(job) != keys:
        raise ValueError('Invalid worker job')
    if not HEX.fullmatch(str(job['key'])) or not HEX.fullmatch(str(job['sha'])):
        raise ValueError('Invalid media signature')
    if (type(job['bytes']) is not int or not 0 < job['bytes'] <= MAX_BYTES
            or not re.fullmatch(r'[A-Za-z0-9_.-]{1,180}', str(job['name'])) or '..' in job['name']
            or not re.fullmatch(r'[0-9]{1,22}', str(job['mtime'])) or job['tier'] not in ('fast', 'full')):
        raise ValueError('Invalid media job fields')
    for key, maximum in (('width', 8192), ('height', 8192), ('duration', 3600), ('fps', 240)):
        n = job[key]
        if type(n) not in (int, float) or not math.isfinite(n) or not 0 < n <= maximum:
            raise ValueError('Unsupported media dimensions or timeline')
    orientation = media_orientation.normalize(job['orientation'])
    relative=Path(job['relativePath'])
    if (relative.is_absolute() or '..' in relative.parts or len(relative.parts)!=4
            or not re.fullmatch(r'[a-z0-9_-]{1,40}',relative.parts[0]) or relative.parts[1]!='videos'
            or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',relative.parts[2])
            or not re.fullmatch(r'[a-f0-9]{16}-'+re.escape(job['name']),relative.parts[3])):
        raise ValueError('Invalid archive-relative source')
    if orientation != job['orientation'] or job_key(job) != job['key']:
        raise ValueError('Media profile signature changed')
    return job


def cpu_sample():
    return [int(v) for v in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]


def capacity(config, job=None):
    a = cpu_sample(); time.sleep(.12); b = cpu_sample()
    delta = [y-x for x, y in zip(a, b)]; total = sum(delta)
    used = 100 * (total-delta[3]-delta[4])/total if total > 0 else 100
    fields = {line.split(':')[0]: int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if ':' in line}
    cores = os.cpu_count() or 1
    try: temperature = float(Path('/sys/class/thermal/thermal_zone0/temp').read_text())/1000
    except (OSError, ValueError): temperature = None
    try: mhz = float(Path('/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq').read_text())/1000
    except (OSError, ValueError): mhz = 1000
    throttle = 0
    if shutil.which('vcgencmd'):
        try: throttle = int(subprocess.check_output(['vcgencmd', 'get_throttled'], timeout=1, text=True).strip().split('=')[1], 16) & 15
        except (OSError, ValueError, subprocess.SubprocessError): pass
    root = Path(config['cache']); free = shutil.disk_usage(root).free
    reserve = max(384*1024**2, int(fields['MemTotal']*.15))
    estimated = int(job['width']*job['height']*(36 if job['tier']=='full' else 18)+192*1024**2) if job else 192*1024**2
    reasons = []
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):reasons.append('encoder tools unavailable')
    if used >= config.get('maxCpuPercent', 85): reasons.append('foreground CPU busy')
    if fields['MemAvailable'] < reserve+estimated: reasons.append('RAM reserved for capture and viewing')
    if temperature is not None and temperature >= config.get('maxTemperatureC', 78): reasons.append('temperature guard')
    if throttle: reasons.append('power or thermal throttling')
    if free < config.get('reserveBytes', 2*1024**3)+(job['bytes']*2 if job else 0): reasons.append('working-space reserve')
    if (root/'encode.lock').exists():
        with (root/'encode.lock').open('a') as lock:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: reasons.append('worker occupied')
    local = False
    if job:
        local = bool(local_source(config, job)) or (root/('source-'+job['sha']+'.bin')).is_file()
    result=dict(version=VERSION, hostname=__import__('socket').gethostname(), cores=cores,
                cpuPercent=round(used, 1), availableMemoryBytes=fields['MemAvailable'], totalMemoryBytes=fields['MemTotal'],
                temperatureC=temperature, currentThrottle=throttle, cpuMHz=mhz, freeBytes=free,
                ready=not reasons, reasons=reasons, localSource=local,
                capabilities=['preview-fast', 'preview-full', 'analysis-video-proxy'],
                score=round(cores*(1-used/100)*mhz/1000, 3), sampleEpoch=time.time())
    result.update(background_guard.capability(config));return result


def local_source(config, job):
    for directory in config.get('sourceRoots', [])[:4]:
        root = Path(directory)
        for path in (root/job['name'],root/job['relativePath']):
            try:
                if root.resolve()!=root or any(p.is_symlink() for p in [path,*path.parents] if p!=root.parent):continue
                s=path.stat()
                # Archive import preserves content but may have a different file
                # mtime. The full SHA-256 check below is the authority.
                if path.is_file() and os.access(path,os.R_OK) and s.st_size==job['bytes']:return path
            except OSError:pass
    return None


def checksum(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):value.update(chunk)
    return value.hexdigest()


def packet_timeline(path, fps):
    """Recover a legacy container's missing duration from its actual timestamps."""
    command=['ffprobe','-v','error','-protocol_whitelist','file,pipe','-select_streams','v:0',
             '-show_packets','-show_entries','packet=pts_time,dts_time,duration_time',
             '-of','compact=p=0:nk=0',str(path)]
    first=None;last=0.0;count=0;size=0
    # A separate bounded metadata scan is needed only for old/unfinalized MKV
    # files. Stream bounded lines, cap total output, and kill the metadata scan
    # after 20 seconds. No pixel decoding, source writes, or huge temporary file.
    child=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
    timeout=threading.Timer(20,child.kill);timeout.daemon=True;timeout.start()
    try:
        while True:
            line=child.stdout.readline(4097)
            if not line:break
            size+=len(line)
            if len(line)>4096 or size>64*1024**2:raise ValueError('Video timeline metadata is too large')
            fields=dict(field.split('=',1) for field in line.strip().split('|') if '=' in field)
            if not any(key in fields for key in ('pts_time','dts_time')):continue
            count+=1;stamp=float('nan')
            for key in ('pts_time','dts_time'):
                try:stamp=float(fields.get(key,'nan'))
                except (ValueError,TypeError):continue
                if math.isfinite(stamp):break
            if not math.isfinite(stamp):continue
            try:span=float(fields.get('duration_time',0))
            except (ValueError,TypeError):span=0
            if not math.isfinite(span) or span<=0:span=1/fps if fps>0 else 0
            first=stamp if first is None else min(first,stamp)
            last=max(last,stamp+span)
        if child.wait(timeout=2):raise ValueError('Video timeline scan failed or timed out')
    finally:
        timeout.cancel()
        if child.poll() is None:child.kill()
        child.wait(timeout=2)
        child.stdout.close()
    duration=last-first if first is not None else 0
    if not math.isfinite(duration) or duration<=0:raise ValueError('Video timeline could not be read')
    return duration,count


def probe(path, packets=False):
    command=['ffprobe','-v','error','-protocol_whitelist','file,pipe','-select_streams','v:0']
    if packets:command+=['-count_packets']
    command+=['-show_entries','stream=codec_name,width,height,avg_frame_rate,nb_read_packets:format=duration','-of','json',str(path)]
    p=subprocess.run(command,capture_output=True,text=True,timeout=20,check=True)
    raw=json.loads(p.stdout); video=raw['streams'][0]
    rate=str(video.get('avg_frame_rate','0/1')).split('/')
    fps=float(rate[0])/float(rate[1]) if float(rate[1]) else 0
    try:duration=float(raw.get('format',{}).get('duration',0))
    except (ValueError,TypeError):duration=0
    count=int(video.get('nb_read_packets') or 0)
    if not math.isfinite(duration) or duration<=0:
        duration,timeline_count=packet_timeline(path,fps)
        if packets:count=timeline_count
    return dict(width=int(video['width']),height=int(video['height']),codec=video['codec_name'],
                fps=fps,duration=duration,packets=count)


def command(source, target, job, threads, budget=MAX_BYTES, codec=None):
    # Decoder/filter limits go BEFORE input too; an encoder-only limit does not
    # stop large MJPEG decoding from oversubscribing the camera computer.
    vf=media_orientation.video_filters(job['orientation'])
    if job['tier']=='fast':vf+=" ,scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2".replace(' ,',',')
    # MJPEG supports reduced-size DCT decoding. This avoids decoding every 8-MP
    # pixel just to make a 720p quick copy; full downloads always decode all pixels.
    lowres=['-lowres','2'] if job['tier']=='fast' and codec=='mjpeg' and max(job['width'],job['height'])>2560 else []
    return ['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-protocol_whitelist','file,pipe',
            '-threads','1','-filter_threads','1',*lowres,'-i',str(source),'-map','0:v:0','-map','0:a?',
            '-vf',vf,'-c:v','libx264','-threads',str(threads),'-preset','ultrafast',
            '-crf','24' if job['tier']=='fast' else '18','-vsync','0','-pix_fmt','yuv420p',
            '-c:a','aac','-b:a','128k','-map_metadata','-1','-metadata:s:v:0','rotate=0',
            '-fs',str(budget),'-movflags','+faststart','-f','mp4',str(target)]


def cleanup(config, protected,archive_lease=False):
    root=Path(config['cache']);files=[];removed=0
    archive_busy=False
    if not archive_lease and fcntl and (root/'archive.lock').is_file():
        with (root/'archive.lock').open('a') as archive_lock:
            try:fcntl.flock(archive_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:archive_busy=True
    for p in root.iterdir():
        if archive_busy and (p.name.endswith('.zip') and (HEX.fullmatch(p.stem) or p.name.startswith('.archive-'))):continue
        if p.is_file() and not p.is_symlink() and re.fullmatch(r'(?:(?:source-)?[a-f0-9]{64}\.(?:bin|mp4|json|tmp|zip)|\.input-[A-Za-z0-9_-]{6,64}|\.output-[A-Za-z0-9_-]{6,64}\.mp4|\.archive-[A-Za-z0-9_-]{6,64}\.zip)',p.name):
            s=p.stat(); files.append((s.st_mtime,s.st_size,p))
    size=sum(s for _,s,_ in files)
    for modified,amount,path in sorted(files):
        if path.name in protected:continue
        if size<=config.get('maxCacheBytes',4*1024**3) and time.time()-modified<config.get('cacheHours',24)*3600:continue
        path.unlink();size-=amount;removed+=1
    return removed


def cache_root(config):
    root=Path(config['cache'])
    if (root.resolve()!=root or not root.is_dir() or root.stat().st_uid!=os.getuid()
            or root.stat().st_mode&0o077):raise ValueError('Unsafe worker directory')
    return root


def sweep(config):
    """Timer-driven expiry, even with no queued work. Never race an encoder."""
    root=cache_root(config)
    with (root/'encode.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return dict(cacheBusy=True,removedCacheFiles=0,originalsTouched=False)
        with (root/'archive.lock').open('a') as archive_lock:
            try:fcntl.flock(archive_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return dict(cacheBusy=True,removedCacheFiles=0,originalsTouched=False)
            return dict(cacheBusy=False,removedCacheFiles=cleanup(config,set(),archive_lease=True),originalsTouched=False)


def render(config, job, stdin, emit, *, background=False, background_scope=None):
    root=Path(config['cache']); lock=(root/'encode.lock').open('a')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close();emit({'state':'busy','message':'Worker occupied'});return
    temp=None;child=None;guard=None
    try:
        if background and config.get('backgroundGuard') is True:
            guard=background_guard.Monitor(config,lambda:capacity(config,job))
        target=root/(job['key']+'.mp4');info=root/(job['key']+'.json')
        cached=root/('source-'+job['sha']+'.bin')
        cleanup(config,{cached.name,target.name,info.name})
        if not target.is_symlink() and not info.is_symlink() and target.is_file() and info.is_file():
            saved=json.loads(info.read_text())
            if saved['job']==job and target.stat().st_size==saved['bytes']:
                os.utime(target,None);os.utime(info,None)
                emit({'state':'accepted','input':'cached'});emit(dict(saved,state='complete'));return target
        source=local_source(config,job)
        if source is None and cached.is_file() and not cached.is_symlink() and cached.stat().st_size==job['bytes']:source=cached
        if source is not None and checksum(source)!=job['sha']:source=None
        if source is None:
            cleanup(config,{cached.name,target.name,info.name})
            if shutil.disk_usage(root).free<config.get('reserveBytes',2*1024**3)+job['bytes']*2:
                emit({'state':'busy','message':'Working-space reserve'});return
            emit({'state':'accepted','input':'upload'})
            fd,temporary=tempfile.mkstemp(prefix='.input-',dir=root);temp=Path(temporary);remaining=job['bytes'];digest=hashlib.sha256()
            with os.fdopen(fd,'wb') as output:
                while remaining:
                    body=stdin.read(min(1024*1024,remaining))
                    if not body:raise OSError('Source transfer interrupted')
                    remaining-=len(body);output.write(body);digest.update(body)
            if digest.hexdigest()!=job['sha']:raise ValueError('Transferred source checksum mismatch')
            os.replace(temp,cached);temp=None;source=cached
        else:emit({'state':'accepted','input':'local'})
        if guard:guard.check(force=True)
        actual=probe(source,packets=True)
        if (actual['width']!=job['width'] or actual['height']!=job['height']
                or abs(actual['duration']-job['duration'])>max(.15,job['duration']*.002)):
            raise ValueError('Source properties changed')
        # Keep a core reserved; Nice also gives foreground camera/UI work priority.
        quiet = background and config.get('quietBackground') is True
        threads=1 if quiet else max(1,min(config.get('maxThreads',2),(os.cpu_count() or 1)-1))
        fd,temporary=tempfile.mkstemp(prefix='.output-',suffix='.mp4',dir=root);os.close(fd);temp=Path(temporary)
        with tempfile.TemporaryFile() as errors:
            budget=min(MAX_BYTES,shutil.disk_usage(root).free-config.get('reserveBytes',2*1024**3))
            if budget<16*1024**2:raise OSError('Working-space reserve')
            args=command(source,temp,job,threads,budget,actual['codec'])
            if guard:
                guard.begin();emit({'state':'processing','backgroundGuardVersion':1})
            if quiet:
                import background_media
                child=background_media.start(args,timeout=max(30,min(2400,int(config.get('timeoutSeconds',600)))),scope=background_scope,job_key=job['key'],stdout=subprocess.DEVNULL,stderr=errors,start_new_session=True)
            else:
                child=subprocess.Popen(args,stdout=subprocess.DEVNULL,stderr=errors,start_new_session=True)
            def stop(_signal,_frame):
                child.terminate()
                raise InterruptedError('Worker disconnected')
            previous={s:signal.signal(s,stop) for s in (signal.SIGHUP,signal.SIGTERM)}
            try:
                if guard:guard.wait(child)
                else:child.wait(timeout=config.get('timeoutSeconds',600))
            except BaseException:
                child.kill();child.wait();raise
            finally:
                for s,handler in previous.items():signal.signal(s,handler)
            if child.returncode:
                errors.seek(0);raise OSError('Encoder failed: '+errors.read(1200).decode(errors='replace'))
        result=probe(temp,packets=True)
        if (result['codec']!='h264' or abs(result['duration']-job['duration'])>max(.15,job['duration']*.002)
                or not actual['packets'] or result['packets']!=actual['packets']):
            raise OSError('Derivative timeline or frame validation failed')
        if job['tier']=='full':
            w,h=job['width'],job['height']
            if job['orientation']['cameraRotation'] in (90,270):w,h=h,w
            if job['orientation']['cameraRotation']%90==0 and (result['width'],result['height'])!=((w+1)//2*2,(h+1)//2*2):
                raise OSError('Full-resolution dimensions changed')
        os.replace(temp,target);temp=None
        saved=dict(job=job,bytes=target.stat().st_size,sha=checksum(target),properties=result)
        pending=info.with_suffix('.tmp');pending.write_text(json.dumps(saved));os.replace(pending,info)
        emit(dict(saved,state='complete'));return target
    except background_guard.Yield as error:
        value={'state':'busy','message':str(error)}
        if isinstance(error,background_guard.Budget):value.update(reasonCode='background-time-budget',retryAfter=300)
        emit(value);return None
    finally:
        if guard:guard.close()
        if child is not None and child.poll() is None:child.kill();child.wait(timeout=3)
        if temp is not None:temp.unlink(missing_ok=True)
        lock.close()


def main():
    config=json.loads(CONFIG.read_text());cache_root(config)
    # Do not add 15 again when the coordinator already runs at Nice=15.
    os.nice(max(0,15-os.getpriority(os.PRIO_PROCESS,0)))
    if sys.argv[1:]==['--cleanup']:
        print(json.dumps(sweep(config)),flush=True);return
    if sys.argv[1:]:raise ValueError('Unsupported worker arguments')
    raw=sys.stdin.buffer.readline(16385)
    if len(raw)>16384:raise ValueError('Worker request too large')
    request=json.loads(raw)
    if (not isinstance(request,dict) or not {'action','job'}<=set(request)
            or set(request)-{'action','job','background','backgroundScope'}
            or request['action'] not in ('capacity','render','archive-capacity','archive')
            or 'background' in request and (request['action']!='render' or type(request['background']) is not bool)
            or 'backgroundScope' in request and (request.get('background') is not True
                or not isinstance(request['backgroundScope'],str) or not re.fullmatch(r'ccc-background-media-[a-f0-9]{32}\.scope',request['backgroundScope']))):
        raise ValueError('Unsupported worker action')
    if request['action'] in ('archive-capacity','archive'):
        import workload_archive
        job=workload_archive.validate(request['job']) if request['job'] is not None else None
        def archive_emit(value):sys.stdout.buffer.write(json.dumps(value,separators=(',',':')).encode()+b'\n');sys.stdout.buffer.flush()
        if request['action']=='archive-capacity':archive_emit(workload_archive.capacity(config,job));return
        if job is None:raise ValueError('Missing archive job')
        def send_archive(target):
            try:
                with target.open('rb') as output:shutil.copyfileobj(output,sys.stdout.buffer,1024*1024)
                sys.stdout.buffer.flush()
            finally:
                # Finished archive results are handed back, not retained in the
                # worker cache. Large active work has its own disk reserve.
                if not target.is_symlink():target.unlink(missing_ok=True)
        workload_archive.assemble(config,job,sys.stdin.buffer,archive_emit,send=send_archive)
        return
    job=validate(request['job']) if request['job'] is not None else None
    def emit(value):sys.stdout.buffer.write(json.dumps(value,separators=(',',':')).encode()+b'\n');sys.stdout.buffer.flush()
    if request['action']=='capacity':emit(capacity(config,job));return
    if job is None:raise ValueError('Missing worker job')
    current=capacity(config,job)
    if not current['ready']:emit({'state':'busy','message':'; '.join(current['reasons'])});return
    # The coordinator reserves a slot after its fresh capacity check. A worker
    # still enforces an atomic one-encoder lock and a local free-space reserve.
    target=render(config,job,sys.stdin.buffer,emit,background=request.get('background',False),background_scope=request.get('backgroundScope'))
    if target:
        with target.open('rb') as output:shutil.copyfileobj(output,sys.stdout.buffer,1024*1024)
        sys.stdout.buffer.flush()


if __name__=='__main__':
    try:main()
    except Exception as error:
        print(json.dumps({'state':'error','message':str(error)[-1400:]}),flush=True)
        sys.exit(1)
