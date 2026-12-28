"""Bounded read-only H.264 consumers of the companion's existing camera owner."""
from collections import deque
import threading
import time

import h264_wire


class NativeH264:
    def __init__(self):
        self.condition=threading.Condition();self.generation='';self.camera_id=''
        self.frames=deque();self.bytes=0;self.last_sequence=None;self.last_pts=None
        self.seen=0;self.closed=True;self.clients=threading.BoundedSemaphore(4)
        self.times=deque(maxlen=240)

    def configure(self,generation,camera_id):
        with self.condition:
            self.generation=generation;self.camera_id=camera_id;self.frames.clear();self.bytes=0
            self.last_sequence=None;self.last_pts=None;self.seen=0;self.closed=False;self.times.clear()
            self.condition.notify_all()

    def invalidate(self,generation):
        with self.condition:
            if generation!=self.generation:return
            self.closed=True;self.frames.clear();self.bytes=0;self.condition.notify_all()

    def publish(self,sequence,pts,keyframe,data,generation):
        h264_wire.validate_access_unit(data,keyframe)
        with self.condition:
            if self.closed or generation!=self.generation:return False
            if (self.last_sequence is not None and sequence!=self.last_sequence+1
                    or self.last_pts is not None and pts<=self.last_pts):
                self.invalidate(generation);return False
            if self.last_sequence is None:
                h264_wire.validate_access_unit(data,keyframe,first=True)
            self.last_sequence=sequence;self.last_pts=pts;self.seen=time.monotonic()
            self.frames.append((sequence,pts,keyframe,data));self.bytes+=len(data);self.times.append(self.seen)
            while len(self.frames)>64 or self.bytes>h264_wire.MAX_AU:
                self.bytes-=len(self.frames.popleft()[3])
            self.condition.notify_all();return True

    def capability(self,plan):
        with self.condition:
            if (self.closed or not self.frames or time.monotonic()-self.seen>2
                    or plan.get('cameraId')!=self.camera_id
                    or plan.get('captureGeneration')!=self.generation):return None
            stamps=[t for t in self.times if t>=time.monotonic()-3]
            rate=(len(stamps)-1)/(stamps[-1]-stamps[0]) if len(stamps)>1 and stamps[-1]>stamps[0] else None
            return {'version':2,'codec':'h264','container':'ccc-h264','path':'/controls/live.h264',
                    'sharedEncoder':True,'timestampUnit':'microseconds','width':plan['width'],
                    'height':plan['height'],'fps':round(rate,3) if rate else plan['fps'],
                    'targetFps':plan['targetFps']}

    def read(self,stream,generation):
        try:
            while generation==self.generation and not self.closed:
                if not self.publish(*h264_wire.read_record(stream),generation):break
        except (OSError,ValueError,EOFError):pass
        finally:
            try:stream.close()
            except OSError:pass
            self.invalidate(generation)

    def serve(self,handler,plan,requested_camera='',requested_generation=''):
        if (not plan or not self.capability(plan) or requested_camera and requested_camera!=self.camera_id
                or requested_generation and requested_generation!=self.generation):
            handler.send_error(503,'Native encoded preview unavailable; use JPEG');return
        if not self.clients.acquire(blocking=False):
            handler.send_error(503,'Native encoded preview capacity busy');return
        try:
            generation=plan['captureGeneration']
            with self.condition:
                ready=self.condition.wait_for(lambda:self.closed or generation!=self.generation
                    or any(frame[2] for frame in self.frames),2)
                if not ready or self.closed or generation!=self.generation:
                    handler.send_error(503,'Waiting for native preview keyframe');return
                initial=next(frame for frame in reversed(self.frames) if frame[2])
                h264_wire.validate_access_unit(initial[3],True,first=True)
                previous=initial[0]-1
            handler.connection.settimeout(3)
            handler.send_response(200);handler.send_header('Content-Type',h264_wire.CONTENT_TYPE)
            handler.send_header('X-Camera-Id',plan['cameraId']);handler.send_header('X-Capture-Generation',generation)
            handler.send_header('Cache-Control','no-store');handler.send_header('Connection','close');handler.end_headers()
            while True:
                with self.condition:
                    self.condition.wait_for(lambda:self.closed or generation!=self.generation
                        or self.last_sequence!=previous,2)
                    if self.closed or generation!=self.generation or time.monotonic()-self.seen>2:break
                    batch=[frame for frame in self.frames if frame[0]>previous]
                    if not batch or batch[0][0]!=previous+1:break
                for sequence,pts,keyframe,data in batch:
                    handler.wfile.write(h264_wire.encode_record(sequence,pts,keyframe,data))
                    previous=sequence
                handler.wfile.flush()
        except (OSError,ValueError,StopIteration):pass
        finally:
            self.clients.release();handler.close_connection=True
