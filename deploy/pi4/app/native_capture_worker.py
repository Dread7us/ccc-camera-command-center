#!/usr/bin/env python3
"""Opt-in single CSI owner: unchanged q88 JPEG output and isolated live H.264.

Importing this module never imports Picamera2 or opens a camera. The companion
retains process ownership and all still/history/recording behavior. H.264 never
blocks the JPEG callback or writes an archive file.
"""
import argparse
from collections import deque
import json
import math
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import h264_wire

CONFIG = Path('/etc/tcamera-native-capture.json')
MAX_PENDING = 16 * 1024 * 1024
FAILURES = set()
FAILURE_LOCK = threading.Lock()


def feature_enabled(info, profile, config=CONFIG):
    """Only the explicitly enrolled, measured physical camera/profile opts in."""
    try:
        if info.get('backend') != 'libcamera' or str(info.get('model','')).lower() != 'imx708': return False
        if (profile.get('width'), profile.get('height')) != (1920,1080): return False
        value_stat = config.stat()
        if config.is_symlink() or value_stat.st_size > 4096 or value_stat.st_mode & 0o022: return False
        if os.name == 'posix' and value_stat.st_uid != 0: return False
        value = json.loads(config.read_text())
        if (not isinstance(value,dict) or set(value) != {'enabled','cameraId','profile'}
                or value['enabled'] is not True or value['cameraId'] != info.get('id')
                or value['profile'] != profile): return False
        with FAILURE_LOCK: return (info['id'],tuple(sorted(profile.items()))) not in FAILURES
    except (OSError,ValueError,TypeError,KeyError): return False


def mark_failed(camera):
    if getattr(camera,'native_owner',False):
        with FAILURE_LOCK:
            FAILURES.add((camera.info['id'],tuple(sorted(camera.output_profile.items()))))


def launch(info, profile, tuning_file=''):
    """Return one Popen plus its encoded-preview pipe; no shell or second owner."""
    read_fd, write_fd = os.pipe()
    args = [sys.executable,str(Path(__file__).resolve()),'--camera',str(info['index']),
            '--sensor-id',str(info['device']),'--width',str(profile['width']),
            '--height',str(profile['height']),'--framerate',str(profile['fps']),
            '--h264-fd',str(write_fd)]
    if tuning_file: args.extend(['--tuning-file',tuning_file])
    stream = None
    try:
        stream = os.fdopen(read_fd,'rb',buffering=0)
        process = subprocess.Popen(args,stdout=subprocess.PIPE,stderr=sys.stderr,
                                   pass_fds=(write_fd,),bufsize=0)
        return process,stream
    except BaseException:
        if stream is not None:stream.close()
        else:os.close(read_fd)
        raise
    finally: os.close(write_fd)


class EncodedPipe:
    """Bounded nonblocking preview queue; loss disables only this live branch."""
    def __init__(self, fd, clock=time.monotonic):
        self.fd,self.clock = fd,clock
        self.condition=threading.Condition();self.queue=deque();self.pending=0
        self.sequence=0;self.last_pts=None;self.closed=False;self.reason='';self.thread=None
        os.set_blocking(fd,False)

    def start(self):
        self.thread=threading.Thread(target=self.run,daemon=True,name='native-h264-pipe')
        self.thread.start()

    def disable(self,reason):
        with self.condition:
            if not self.reason:self.reason=str(reason)[:160]
            self.closed=True;self.queue.clear();self.pending=0;self.condition.notify_all()

    def submit(self,frame,keyframe,timestamp):
        with self.condition:
            if self.closed:return False
            try:
                data=bytes(frame)
                if self.last_pts is not None and timestamp <= self.last_pts: raise ValueError('H.264 timestamp did not advance')
                h264_wire.validate_access_unit(data,bool(keyframe),first=self.sequence==0)
                record=h264_wire.encode_record(self.sequence,timestamp,bool(keyframe),data)
                if len(self.queue)>=64 or self.pending+len(record)>MAX_PENDING: raise ValueError('H.264 consumer fell behind')
                self.sequence+=1;self.last_pts=timestamp;self.pending+=len(record);self.queue.append(record)
                self.condition.notify_all();return True
            except (TypeError,ValueError,OverflowError) as error:
                self.disable(error);return False

    def run(self):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda:self.closed or self.queue,1)
                    if self.closed:return
                    if not self.queue:continue
                    record=self.queue.popleft();self.pending-=len(record)
                data=memoryview(record);deadline=self.clock()+2
                while data:
                    if self.closed:return
                    if self.clock()>=deadline:raise TimeoutError('H.264 pipe stalled')
                    if not select.select([], [self.fd], [], .1)[1]:continue
                    try: count=os.write(self.fd,data)
                    except BlockingIOError:continue
                    if not count:raise OSError('H.264 pipe closed')
                    data=data[count:]
        except (OSError,ValueError) as error:self.disable(error)
        finally:
            self.disable('H.264 output ended')
            try:os.close(self.fd)
            except OSError:pass

    def close(self):
        self.disable('H.264 output closed')
        if self.thread:self.thread.join(3)
        else:
            try:os.close(self.fd)
            except OSError:pass


def capture_controls(api, available, fps):
    """Match rpicam's default video controls, setting only supported controls."""
    controls=api.controls
    values={'FrameRate':fps,'NoiseReductionMode':controls.draft.NoiseReductionModeEnum.HighQuality,
            'AeEnable':True,'AwbEnable':True,'Brightness':0.0,'Contrast':1.0,
            'Saturation':1.0,'Sharpness':1.0,'ExposureValue':0.0}
    for name,enum,member in (
            ('AeMeteringMode','AeMeteringModeEnum','CentreWeighted'),
            ('AeExposureMode','AeExposureModeEnum','Normal'),('AwbMode','AwbModeEnum','Auto'),
            ('AfMode','AfModeEnum','Continuous'),('AfRange','AfRangeEnum','Normal'),
            ('AfSpeed','AfSpeedEnum','Normal')):
        if name in available:values[name]=getattr(getattr(controls,enum),member)
    return {k:v for k,v in values.items() if k in available or k=='FrameRate' and 'FrameDurationLimits' in available}


def validate_options(options):
    if (type(options.camera) is not int or not 0 <= options.camera < 16
            or (options.width,options.height)!=(1920,1080)
            or not math.isfinite(options.framerate) or not 0 < options.framerate <= 240
            or not str(options.sensor_id).startswith('/base/')):
        raise ValueError('Invalid enrolled native capture profile')
    if options.tuning_file:
        path=Path(options.tuning_file)
        if (path.is_symlink() or path.resolve().parent != Path('/usr/share/libcamera/ipa/rpi/vc4')
                or path.name not in ('imx708.json','imx708_noir.json') or not path.is_file()):
            raise ValueError('Invalid camera tuning file')


def run_capture(api,options,jpeg_output,h264_output,stop_event,clock=time.monotonic,sleep=time.sleep):
    """Only tests inject fake APIs. No preferences, archives, or service commands."""
    validate_options(options)
    infos=api.Picamera2.global_camera_info()
    if (options.camera>=len(infos) or str(infos[options.camera].get('Model','')).lower()!='imx708'
            or infos[options.camera].get('Id')!=options.sensor_id):
        raise RuntimeError('Selected physical camera changed')
    camera=None;encoders=[];started=False;last_jpeg=[clock()];fault=[''];cleanup=[]
    def jpeg_frame(frame,keyframe=True,timestamp=None,packet=None,audio=False):
        if stop_event.is_set():return
        try:
            data=bytes(frame)
            if not 1024<=len(data)<=h264_wire.MAX_AU or data[:2]!=b'\xff\xd8' or data[-2:]!=b'\xff\xd9':
                raise ValueError('Incomplete native JPEG')
            remaining=memoryview(data)
            while remaining:
                written=jpeg_output.write(remaining)
                if not written:raise OSError('Native JPEG output closed')
                remaining=remaining[written:]
            jpeg_output.flush();last_jpeg[0]=clock()
        except Exception as error:fault[0]=str(error);stop_event.set()
    def output(callback):
        class Sink(api.Output):
            def outputframe(self,frame,keyframe=True,timestamp=None,packet=None,audio=False):
                if self.recording:callback(frame,keyframe,timestamp,packet,audio)
        return Sink()
    try:
        camera=api.Picamera2(camera_num=options.camera,tuning=options.tuning_file or None)
        controls=capture_controls(api,camera.camera_controls,options.framerate)
        # This is the measured 10-bit sensor mode. No resizing or FPS ceiling is
        # imposed on other saved profiles: they use the unchanged legacy owner.
        config=camera.create_video_configuration(main={'size':(options.width,options.height),'format':'YUV420'},
            raw=None,colour_space=api.ColorSpace.Sycc(),buffer_count=6,queue=False,
            sensor={'output_size':(2304,1296),'bit_depth':10},controls=controls)
        camera.configure(config)
        actual=camera.camera_configuration()
        if tuple(actual['main']['size'])!=(options.width,options.height) or actual['main']['format']!='YUV420':
            raise RuntimeError('Native camera changed requested dimensions')
        if (actual.get('colour_space') != api.ColorSpace.Sycc()
                or tuple(actual.get('sensor',{}).get('output_size',())) != (2304,1296)
                or actual.get('sensor',{}).get('bit_depth') != 10):
            raise RuntimeError('Native camera changed colour space or sensor mode')
        jpeg=api.JpegEncoder(q=88,num_threads=4);encoders.append(jpeg)
        camera.start_encoder(jpeg,output(jpeg_frame),name='main')
        try:
            h264=api.H264Encoder(bitrate=25_000_000,qp=None,repeat=True,iperiod=15,
                                framerate=options.framerate,profile='high')
            encoders.append(h264)
            camera.start_encoder(h264,output(lambda f,k,t,p,a:h264_output.submit(f,k,t)),name='main')
        except Exception as error:
            h264_output.disable('Hardware preview unavailable: '+type(error).__name__)
            if len(encoders)>1 and getattr(encoders[-1],'running',False):
                try:camera.stop_encoder(encoders[-1])
                except Exception:pass  # Final cleanup retries; JPEG ownership remains intact.
        started=True;camera.start(show_preview=False);last_jpeg[0]=clock()
        while not stop_event.is_set():
            if clock()-last_jpeg[0]>8:raise RuntimeError('Native JPEG capture stalled')
            sleep(.1)
        if fault[0]:raise RuntimeError(fault[0])
    finally:
        def clean(action):
            try:action()
            except Exception as error:cleanup.append(type(error).__name__)
        if camera is not None:
            if started:clean(camera.stop)
            for encoder in reversed(encoders):
                if encoder in getattr(camera,'encoders',()):clean(lambda e=encoder:camera.stop_encoder(e))
                elif getattr(encoder,'running',False):clean(encoder.stop)
                if hasattr(encoder,'threads'):clean(lambda e=encoder:e.threads.shutdown(wait=True,cancel_futures=True))
            clean(camera.close)
        clean(h264_output.close)
        if cleanup:print('Native capture cleanup: '+','.join(cleanup),file=sys.stderr)


def load_api():
    from picamera2 import Picamera2
    from picamera2.encoders import JpegEncoder,H264Encoder
    from picamera2.outputs import Output
    from libcamera import ColorSpace,controls
    return SimpleNamespace(Picamera2=Picamera2,JpegEncoder=JpegEncoder,H264Encoder=H264Encoder,
                           Output=Output,ColorSpace=ColorSpace,controls=controls)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--camera',type=int,required=True);parser.add_argument('--sensor-id',required=True)
    parser.add_argument('--width',type=int,required=True);parser.add_argument('--height',type=int,required=True)
    parser.add_argument('--framerate',type=float,required=True);parser.add_argument('--h264-fd',type=int,required=True)
    parser.add_argument('--tuning-file',default='');options=parser.parse_args(argv)
    validate_options(options)
    if not stat.S_ISFIFO(os.fstat(options.h264_fd).st_mode):raise RuntimeError('Expected inherited preview pipe')
    stop=threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,lambda *_:stop.set())
    pipe=EncodedPipe(options.h264_fd);pipe.start()
    try:run_capture(load_api(),options,sys.stdout.buffer,pipe,stop)
    except Exception as error:
        pipe.close();print('Native capture unavailable: '+str(error)[:240],file=sys.stderr);return 70
    return 0


if __name__=='__main__':raise SystemExit(main())
