"""Opt-in bounded media preparation using only cached loopback camera metadata."""
import http.client
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import time

VERSION=1
_PINNED=None
class Yield(OSError):pass
class Budget(Yield):pass

def enabled(config):
    return config.get('backgroundGuard') is True and config.get('maxThreads')==1

def max_seconds(config):
    value=config.get('backgroundMaxSeconds',120)
    if type(value) is not int or not 1<=value<=120:raise Yield('Invalid background time budget')
    return value

def affinity_supported():
    try:
        allowed=os.sched_getaffinity(0)
        return len(allowed)>=4 or _PINNED is not None and allowed=={_PINNED}
    except (AttributeError,OSError):return False

def pin_background():
    global _PINNED
    try:
        allowed=os.sched_getaffinity(0)
        if len(allowed)<4:raise Yield('Background work needs four available CPU cores')
        chosen=max(allowed);os.sched_setaffinity(0,{chosen})
        if os.sched_getaffinity(0)!={chosen}:raise Yield('Background CPU bound could not be verified')
        os.nice(max(0,19-os.getpriority(os.PRIO_PROCESS,0)))
        _PINNED=chosen
    except (AttributeError,OSError) as error:raise Yield('Background CPU bound is unavailable') from error

def capture():
    connection=http.client.HTTPConnection('127.0.0.1',8091,timeout=.4)
    try:
        connection.request('GET','/stream-state',headers={'Connection':'close'})
        response=connection.getresponse();body=response.read(65537)
        if response.status!=200 or len(body)>65536:raise Yield('Native source metadata unavailable')
        value=json.loads(body);pre=value.get('preRoll') or {}
        fps=value.get('fps');target=value.get('targetFps');generation=pre.get('generation')
        if (pre.get('available') is not True or not isinstance(pre.get('cameraId'),str) or not pre['cameraId']
                or not isinstance(generation,(str,int)) or isinstance(generation,bool)
                or not isinstance(fps,(int,float)) or not math.isfinite(fps)
                or not isinstance(target,(int,float)) or not math.isfinite(target) or target<=0
                or fps<target*.98 or not isinstance(value.get('width'),int) or not isinstance(value.get('height'),int)
                or value['width']<=0 or value['height']<=0):
            raise Yield('Native camera cadence has priority')
        status=json.loads(Path('/var/lib/tcamera-hub/events/.companion-status.json').read_text())
        pid=status.get('workerPid');camera=status.get('camera') or {};heartbeat=status.get('heartbeatEpoch')
        if (type(pid) is not int or pid<=1 or not isinstance(camera,dict) or camera.get('id')!=pre['cameraId']
                or status.get('available') is not True or not isinstance(heartbeat,(int,float)) or abs(time.time()-heartbeat)>15):
            raise Yield('Native capture identity unavailable')
        started=Path('/proc',str(pid),'stat').read_text().rsplit(')',1)[1].split()[19]
        return dict(cameraId=pre['cameraId'],generation=str(generation),nativeProcess=str(pid)+':'+started,width=value['width'],height=value['height'],targetFps=target,fps=fps)
    finally:connection.close()

def capability(config):
    if not enabled(config) or not affinity_supported():return {}
    result=dict(backgroundGuardVersion=VERSION,backgroundMaxSeconds=max_seconds(config),backgroundThreads=1,backgroundSourceHealthy=False)
    try:result.update(backgroundCapture=capture(),backgroundSourceHealthy=True)
    except (OSError,ValueError,TypeError,http.client.HTTPException):pass
    return result

def identity(value):
    return tuple(value.get(key) for key in ('cameraId','generation','nativeProcess','width','height','targetFps'))

def healthy(value,expected=None):
    source=value.get('backgroundCapture') or {}
    return (value.get('backgroundSourceHealthy') is True and value.get('backgroundGuardVersion')==VERSION
            and source.get('fps',0)>=source.get('targetFps',1)*.98
            and (expected is None or identity(source)==expected)
            and isinstance(value.get('cpuPercent'),(int,float)) and value['cpuPercent']<70
            and isinstance(value.get('temperatureC'),(int,float)) and value['temperatureC']<70
            and value.get('availableMemoryBytes',0)>=2*1024**3 and value.get('currentThrottle')==0)

class Monitor:
    def __init__(self,config,sample,*,clock=time.monotonic,arm_alarm=True):
        if not enabled(config):raise Yield('Guarded background preparation is not enabled')
        # This process handles one forced command only. Affinity is inherited
        # by decoder/filter/encoder children and ends with this worker process.
        pin_background()
        self.sample=sample;self.clock=clock;self.seconds=max_seconds(config);self.deadline=None;self.arm_alarm=arm_alarm
        self.bad=0;self.last=clock();self.previous=None;self.armed=False
        first=sample()
        if not healthy(first):raise Yield('Waiting for native camera headroom')
        self.expected=identity(first['backgroundCapture'])
        if not healthy(sample(),self.expected):raise Yield('Waiting for stable native camera headroom')
    def begin(self):
        if not healthy(self.sample(),self.expected):raise Yield('Waiting for native camera headroom before encoding')
        self.deadline=self.clock()+self.seconds
        if self.arm_alarm:
            if not hasattr(signal,'SIGALRM') or signal.getitimer(signal.ITIMER_REAL)!=(0.0,0.0):raise Yield('Background deadline mechanism unavailable')
            self.previous=signal.signal(signal.SIGALRM,self.expired)
            signal.setitimer(signal.ITIMER_REAL,self.seconds);self.armed=True

    def expired(self,*unused):raise Budget('Background preparation yielded at its time budget')

    def check(self,force=False):
        now=self.clock()
        if self.deadline is not None and now>=self.deadline:self.expired()
        if not force and now-self.last<2:return
        self.last=now
        try:good=healthy(self.sample(),self.expected)
        except (OSError,ValueError,TypeError,http.client.HTTPException):good=False
        self.bad=0 if good else self.bad+1
        if self.bad>=2:raise Yield('Background preparation yielded for native camera health')

    def wait(self,child):
        if self.deadline is None:raise Yield('Background encode deadline was not started')
        while True:
            self.check()
            try:
                result=child.wait(timeout=min(1,max(.01,self.deadline-self.clock())))
                self.close();self.deadline=None;return result
            except subprocess.TimeoutExpired:pass

    def close(self):
        if self.armed:
            signal.setitimer(signal.ITIMER_REAL,0);signal.signal(signal.SIGALRM,self.previous);self.armed=False
