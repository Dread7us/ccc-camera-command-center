"""A separate CPU-limited scope for background FFmpeg only; no service limits.

Importing is inert. The scope's command is a fixed Python helper plus base64
JSON, so old systemd-run environment expansion cannot rewrite media filenames.
"""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import uuid

SCOPE = re.compile(r'ccc-background-media-[a-f0-9]{32}\.scope\Z')
QUEUE = Path('/var/lib/camera-storage/workload.sqlite')


def new_scope():
    return 'ccc-background-media-' + uuid.uuid4().hex + '.scope'


def promote(unit, runner=subprocess.run):
    """Uncap only the exact coordinator-owned background scope."""
    if not isinstance(unit, str) or not SCOPE.fullmatch(unit):
        raise ValueError('Invalid owned background scope')
    result = runner(['/usr/bin/systemctl', 'set-property', '--runtime', unit, 'CPUQuota='],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    return result.returncode == 0


def cancel(unit, runner=subprocess.run):
    """Kill only this coordinator-owned scope, including after worker death."""
    if not isinstance(unit, str) or not SCOPE.fullmatch(unit):
        raise ValueError('Invalid owned background scope')
    result = runner(['/usr/bin/systemctl', 'kill', '--kill-who=all', '--signal=SIGKILL', unit],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    return result.returncode == 0


def promoted_before_start(job_key, queue=QUEUE):
    if not isinstance(job_key, str) or not re.fullmatch(r'[a-f0-9]{64}', job_key):
        raise ValueError('Invalid background queue identity')
    # This covers promotion before the scope exists. Once the helper starts,
    # the scope exists and the coordinator's post-DB-commit uncap handles races.
    connection = sqlite3.connect(queue.as_uri() + '?mode=ro', uri=True, timeout=2)
    try:
        row = connection.execute('SELECT priority,state FROM jobs WHERE key=?', (job_key,)).fetchone()
        if not row or row[1] != 'running':
            raise OSError('Background job was cancelled or its lease ended')
        return row[0] <= 20
    finally:
        connection.close()


class Process:
    def __init__(self, child, unit, runner=subprocess.run):
        self.child, self.unit, self.runner = child, unit, runner

    @property
    def returncode(self):
        return self.child.returncode

    def wait(self, timeout=None):
        return self.child.wait(timeout=timeout)

    def poll(self):
        return self.child.poll()

    def _signal(self, name):
        # The unit name is generated here, never supplied by media/job input.
        if not SCOPE.fullmatch(self.unit):
            raise ValueError('Invalid owned background scope')
        try:
            self.runner(['/usr/bin/systemctl', 'kill', '--kill-who=all', '--signal=' + name, self.unit],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        finally:
            if self.child.poll() is None:
                if name == 'SIGKILL': self.child.kill()
                else: self.child.terminate()

    def terminate(self):
        self._signal('SIGTERM')

    def kill(self):
        self._signal('SIGKILL')


def start(command, *, timeout, scope=None, job_key=None, popen=subprocess.Popen, runner=subprocess.run, **kwargs):
    """No unrestricted fallback: a missing quota mechanism defers this job."""
    if os.name != 'posix' or os.geteuid() != 0 or not Path('/sys/fs/cgroup/cgroup.controllers').is_file():
        raise OSError('Quiet background CPU control is unavailable')
    if not Path('/usr/bin/systemd-run').is_file() or not Path('/usr/bin/ffmpeg').is_file():
        raise OSError('Quiet background tools are unavailable')
    if not isinstance(command, list) or not command or command[0] not in ('ffmpeg', '/usr/bin/ffmpeg'):
        raise ValueError('Only fixed background FFmpeg is allowed')
    if any(not isinstance(arg, str) or '\x00' in arg for arg in command):
        raise ValueError('Invalid background FFmpeg arguments')
    if type(timeout) is not int or not 30 <= timeout <= 2400:
        raise ValueError('Invalid background runtime limit')
    unit = new_scope() if scope is None else scope
    if not isinstance(unit, str) or not SCOPE.fullmatch(unit): raise ValueError('Invalid owned background scope')
    if job_key is not None and (not isinstance(job_key, str) or not re.fullmatch(r'[a-f0-9]{64}', job_key)):
        raise ValueError('Invalid background queue identity')
    owner = [os.getpid(), Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19]]
    payload = base64.b64encode(json.dumps(dict(args=command[1:], scope=unit, jobKey=job_key, owner=owner), separators=(',', ':')).encode()).decode()
    if len(payload) > 128 * 1024: raise ValueError('Background command exceeds bound')
    args = ['/usr/bin/systemd-run', '--scope', '--quiet', '--collect', '--unit=' + unit,
            '--description=CCC quiet background media', '--property=CPUAccounting=yes',
            '--property=CPUQuota=25%', '--property=CPUQuotaPeriodSec=100ms',
            '--property=BindsTo=camera-storage.service', '--property=After=camera-storage.service',
            '--property=RuntimeMaxSec=' + str(timeout), '/usr/bin/python3', '-I',
            str(Path(__file__).resolve()), '--exec', payload]
    return Process(popen(args, **kwargs), unit, runner)


def main():
    if len(sys.argv) != 3 or sys.argv[1] != '--exec' or len(sys.argv[2]) > 128 * 1024:
        raise ValueError('Invalid background helper invocation')
    value = json.loads(base64.b64decode(sys.argv[2], validate=True))
    if not isinstance(value, dict) or set(value) != {'args','scope','jobKey','owner'} or not SCOPE.fullmatch(value.get('scope','')):
        raise ValueError('Invalid background helper identity')
    args = value['args']
    if not isinstance(args, list) or any(not isinstance(value, str) or '\x00' in value for value in args):
        raise ValueError('Invalid background arguments')
    owner = value['owner']
    if (not isinstance(owner,list) or len(owner)!=2 or type(owner[0]) is not int or owner[0]<=1
            or not isinstance(owner[1],str) or not owner[1].isdigit()
            or Path('/proc',str(owner[0]),'stat').read_text().rsplit(')',1)[1].split()[19]!=owner[1]):
        raise OSError('Background worker owner no longer exists')
    if promoted_before_start(value['jobKey']) and not promote(value['scope']):
        raise OSError('Interactive promotion could not release the background quota')
    os.nice(max(0, 19 - os.getpriority(os.PRIO_PROCESS, 0)))
    command = ['/usr/bin/ffmpeg', *args]
    if Path('/usr/bin/ionice').is_file(): command = ['/usr/bin/ionice', '-c', '3', *command]
    os.execv(command[0], command)


if __name__ == '__main__':
    main()
