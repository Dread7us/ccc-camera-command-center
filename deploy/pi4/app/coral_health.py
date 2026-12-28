"""Bound silent native inference hangs without changing media or TPU results."""
import contextlib
import faulthandler
import os
import sys
import threading
import time


class WorkerWatchdog:
    """Observe real progress, not merely that the process still exists.

    A native TPU invoke can wait forever while holding the shared interpreter
    lock. Only a process restart can safely release that interpreter. systemd's
    existing Restart=always policy handles exit 75; no media is removed here.
    """
    def __init__(self, *, loop_timeout=120, inference_timeout=60,
                 clock=time.monotonic, terminate=os._exit):
        self.clock, self.terminate = clock, terminate
        self.loop_timeout, self.inference_timeout = loop_timeout, inference_timeout
        self.lock = threading.Lock()
        self.loop_at = clock()
        self.inference_at = None
        self.stopped = threading.Event()

    def beat(self):
        with self.lock:
            self.loop_at = self.clock()

    @contextlib.contextmanager
    def inference(self):
        # Call only after acquiring the interpreter's serialization lock.
        with self.lock:
            self.inference_at = self.clock()
        try:
            yield
        finally:
            with self.lock:
                self.inference_at = None

    def stalled_reason(self):
        with self.lock:
            now = self.clock()
            if self.inference_at is not None and now - self.inference_at > self.inference_timeout:
                return 'Coral inference exceeded its bounded runtime'
            if now - self.loop_at > self.loop_timeout:
                return 'Coral foreground loop stopped reporting progress'
        return ''

    def check(self):
        reason = self.stalled_reason()
        if reason:
            print(reason + '; restarting only the analysis worker. Originals retained.',
                  file=sys.stderr, flush=True)
            try:
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            except (OSError, RuntimeError):
                pass
            self.terminate(75)
        return reason

    def start(self):
        def monitor():
            while not self.stopped.wait(5):
                if self.check():
                    return
        threading.Thread(target=monitor, daemon=True, name='coral-progress-watchdog').start()
        return self

    def stop(self):
        self.stopped.set()
