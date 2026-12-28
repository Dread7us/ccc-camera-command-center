"""Private, read-only warmed Drive downloads; upload/deletion authority stays out.

The caller still counts and SHA-checks every byte and rechecks its local source.
A failed admission/startup falls back to the existing one-shot read-back command.
"""
import atexit
import base64
import configparser
import contextlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 256 * 1024**2
START_SECONDS = 10
READ_SECONDS = 60
IDLE_SECONDS = 90
RUNTIME_SECONDS = 3600
ACTIVE_COOLDOWN_SECONDS = 1800
RUNTIME = Path('/run/ccc-cloud-readback')
NETWORK_ENV = ('RES_OPTIONS', 'GODEBUG', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
               'NO_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
               'SSL_CERT_FILE', 'SSL_CERT_DIR')


class CleanupPending(OSError):
    """Never start a fallback transfer while an old reader might still run."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        return None


def _http(request, timeout):
    # Loopback credentials must never follow redirects or an external proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout)


def _stamp(path):
    info = Path(path).lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or info.st_nlink != 1):
        raise OSError('Private read-back file identity unavailable')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _selected(value, relative):
    if (not isinstance(value, dict) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', value.get('remote', ''))
            or not isinstance(value.get('folder'), str) or not 1 <= len(value['folder']) <= 180
            or value['folder'].startswith('-') or not re.fullmatch(r'[A-Za-z0-9_ ./-]+', value['folder'])
            or any(p in ('', '.', '..') for p in value['folder'].split('/'))):
        raise ValueError('Invalid read-back destination')
    if (not isinstance(relative, str) or not 1 <= len(relative) < 1024
            or not re.fullmatch(r'[A-Za-z0-9_./-]+', relative)
            or PurePosixPath(relative).is_absolute()
            or any(p in ('', '.', '..') for p in relative.split('/'))):
        raise ValueError('Invalid read-back object')
    return value['remote'] + ':' + value['folder']


def _drive(config, remote):
    info = Path(config).lstat()
    if stat.S_IMODE(info.st_mode) != 0o600:
        return False
    _stamp(config)
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(config, encoding='utf-8')
    return parser.get(remote, 'type', fallback='') == 'drive'


def _admitted():
    import psutil
    return (psutil.cpu_percent(interval=.25) <= 55
            and int(Path('/sys/class/thermal/thermal_zone0/temp').read_text()) < 65000
            and psutil.virtual_memory().available >= 1216 * 1024**2)


def _birth(pid):
    return Path('/proc', str(pid), 'stat').read_text().rsplit(')', 1)[1].split()[19]


def _alive(state):
    try:
        return _birth(state['pid']) == state['birth']
    except (OSError, ValueError, KeyError):
        return False


def _known_identity(state):
    return type(state.get('pid')) is int and state['pid'] > 0 and str(state.get('birth', '')).isdigit()


def _unit_inactive(unit):
    try:
        result = subprocess.run(['systemctl', 'show', unit, '-p', 'LoadState', '-p', 'ActiveState', '-p', 'MainPID'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3)
        fields = dict(line.split('=', 1) for line in result.stdout.decode().splitlines() if '=' in line)
        return (fields.get('LoadState') == 'not-found' or
                fields.get('MainPID') == '0' and fields.get('ActiveState') in ('inactive', 'failed'))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _private_directory():
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    info = RUNTIME.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise OSError('Private read-back runtime unavailable')


class _Reader:
    def __init__(self, process, response):
        self.process, self.response, self.closed = process, response, False
        self.count = 0

    def read(self, size):
        if self.closed:
            raise OSError('Private cloud read-back closed')
        try:
            self.process.check_config()
            body = self.response.read(min(max(1, size), 1024**2))
            self.count += len(body)
            if self.count > self.process.size:
                raise OSError('Cloud verification size mismatch')
            if not body:
                self.process.eof = True
            return body
        except Exception:
            self.process.failed()
            raise OSError('Cloud read-back interrupted; original retained') from None

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            try:
                if not self.process.eof:
                    self.process.failed()
            finally:
                with contextlib.suppress(Exception):
                    self.response.close()
        finally:
            self.process.release()


class _Process:
    """The existing verification loop consumes this just like a cat process."""
    def __init__(self, manager, state, response, size):
        self.manager, self.state, self.size = manager, state, size
        self.returncode, self.eof, self.released = None, False, False
        self.stdout = _Reader(self, response)

    def check_config(self):
        try:
            valid = not self.state['dead'] and _stamp(self.state['config']) == self.state['stamp']
        except OSError:
            valid = False
        if not valid:
            raise OSError('Cloud connection changed during read-back')

    def failed(self):
        self.returncode = 1
        self.manager.cooldown = time.monotonic() + ACTIVE_COOLDOWN_SECONDS
        self.manager.discard(self.state)

    def wait(self, timeout=None):
        self.check_config()
        if not self.eof:
            raise OSError('Cloud read-back did not finish')
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        self.failed()

    def release(self):
        if not self.released:
            self.released = True
            self.manager.last_used = time.monotonic()
            self.manager.owner.release()
            self.manager._schedule_idle()


class Manager:
    def __init__(self):
        self.owner = threading.Lock()
        self.state_lock = threading.RLock()
        self.state = None
        self.lease = None
        self.last_used = 0
        self.cooldown = 0
        self.timer = None

    def _lease(self):
        if self.lease is not None:
            return
        import fcntl
        _private_directory()
        fd = os.open(RUNTIME / 'owner.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
                raise OSError('Private read-back ownership unavailable')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
        self.lease = fd

    def _start(self, value, root, config, stamp, binary, environment, rate, key):
        self._lease()
        _stamp(binary)
        worker = Path(__file__).resolve()
        _stamp(worker)
        directory = Path(tempfile.mkdtemp(prefix='ccc-cloud-readback-', dir='/run'))
        unit = directory.name
        state = dict(unit=unit, directory=directory, config=Path(config), stamp=stamp,
                     key=key, dead=False, stopped=False, launched=False, stop_lock=threading.RLock(),
                     started_monotonic=time.monotonic())
        with self.state_lock:
            self.state = state
        private = directory / 'private.json'
        sock = socket.socket()
        try:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        user, password = secrets.token_hex(16), secrets.token_urlsafe(32)
        payload = dict(binary=str(binary), config=str(config), stamp=stamp, root=root, port=port,
                       user=user, password=password, rate=rate,
                       environment={k: environment[k] for k in NETWORK_ENV if k in environment})
        with os.fdopen(os.open(private, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'w') as output:
            json.dump(payload, output)
        state['origin'] = 'http://127.0.0.1:' + str(port)
        state['authorization'] = 'Basic ' + base64.b64encode((user + ':' + password).encode()).decode()
        properties = ['Type=exec', 'CPUQuota=25%', 'MemoryMax=192M', 'TasksMax=64', 'Nice=19', 'UMask=0077',
                      'RuntimeMaxSec=' + str(RUNTIME_SECONDS), 'TimeoutStopSec=3', 'KillMode=control-group',
                      'NoNewPrivileges=true', 'ProtectHome=true', 'ProtectSystem=strict',
                      'StandardOutput=null', 'StandardError=null',
                      'RuntimeDirectory=' + unit, 'RuntimeDirectoryMode=0700',
                      'ReadWritePaths=' + str(directory), 'BindsTo=camera-storage.service',
                      'After=camera-storage.service', 'PartOf=camera-storage.service']
        command = ['systemd-run', '--quiet', '--collect', '--unit', unit]
        for prop in properties:
            command.extend(['-p', prop])
        command.extend(['/usr/bin/python3', '-I', str(worker), '--worker', str(private)])
        try:
            state['launched'] = True
            subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=True, timeout=START_SECONDS)
            state['pid'] = int(subprocess.check_output(['systemctl', 'show', unit, '-p', 'MainPID', '--value'],
                                                      stderr=subprocess.DEVNULL, timeout=3))
            state['birth'] = _birth(state['pid'])
            deadline = time.monotonic() + START_SECONDS
            while True:
                if not _alive(state):
                    raise OSError('Private read-back startup failed')
                try:
                    # This unauthenticated request must be rejected before it
                    # reaches the provider. Credentials never enter an HTTP UI.
                    request = urllib.request.Request(state['origin'] + '/', method='HEAD')
                    with _http(request, timeout=.5):
                        raise OSError('Private read-back authentication unavailable')
                except urllib.error.HTTPError as error:
                    error.close()
                    if error.code == 401:
                        break
                    raise OSError('Private read-back startup failed') from None
                except (urllib.error.URLError, TimeoutError):
                    if time.monotonic() >= deadline:
                        raise OSError('Private read-back startup timed out') from None
                    time.sleep(.1)
            self.last_used = time.monotonic()
            self._schedule_idle()
            return state
        except BaseException:
            self.discard(state)
            raise

    def _schedule_idle(self):
        if self.timer:
            self.timer.cancel()
        self.timer = threading.Timer(IDLE_SECONDS, self._idle)
        self.timer.daemon = True
        self.timer.start()

    def _idle(self):
        if self.owner.acquire(blocking=False):
            try:
                if time.monotonic() - self.last_used >= IDLE_SECONDS:
                    try:
                        self.discard(self.state)
                        return
                    except CleanupPending:
                        pass  # Keep the unresolved worker tracked and retry.
            finally:
                self.owner.release()
        self._schedule_idle()

    def discard(self, state):
        if not state:
            return
        with state['stop_lock']:
            if state['stopped']:
                return
            state['dead'] = True
            stopped = not state.get('launched', True)
            if not stopped:
                try:
                    stopped = subprocess.run(['systemctl', 'stop', state['unit']], stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, timeout=6).returncode == 0
                except (OSError, subprocess.SubprocessError):
                    pass
            if state.get('launched', True) and not _known_identity(state):
                if not _unit_inactive(state['unit']):
                    raise CleanupPending('Private cloud read-back cleanup pending; original retained')
            elif _known_identity(state):
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    if not _alive(state):
                        break
                    os.kill(state['pid'], sig)
                    deadline = time.monotonic() + 1
                    while _alive(state) and time.monotonic() < deadline:
                        time.sleep(.05)
                if _alive(state):
                    raise CleanupPending('Private cloud read-back cleanup pending; original retained')
            directory = state['directory']
            if directory.parent != Path('/run') or not re.fullmatch(r'ccc-cloud-readback-[A-Za-z0-9_-]+', directory.name):
                raise OSError('Private read-back cleanup refused')
            if directory.exists():
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
                    raise OSError('Private read-back cleanup refused')
                shutil.rmtree(directory)
            state['stopped'] = True
            with self.state_lock:
                if self.state is state:
                    self.state = None

    def open(self, value, relative, size, rate, config, binary, environment, timeout=None):
        if not self.owner.acquire(blocking=False):
            with self.state_lock:
                if self.state and self.state['dead'] and not self.state['stopped']:
                    raise CleanupPending('Private cloud read-back cleanup pending; original retained')
            return None
        retain = False
        state = None
        try:
            if self.state and self.state['dead']:
                # Keep unresolved cleanup tracked across calls; releasing a
                # stream owner must never admit a second surviving worker.
                self.discard(self.state)
            if (os.name != 'posix' or os.geteuid() != 0 or type(size) is not int
                    or not 0 < size <= MAX_BYTES or type(rate) is not int or not 1 <= rate <= 1000
                    or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 300 <= timeout <= 900):
                return None
            root = _selected(value, relative)
            if not _drive(config, value['remote']) or not _admitted():
                self.discard(self.state)
                return None
            stamp = _stamp(config)
            key = root, stamp, str(binary), rate, tuple((k, environment.get(k)) for k in NETWORK_ENV)
            state = self.state
            # A worker may not start a transfer that could reach its systemd
            # lifetime limit. Keep the caller's complete legacy transfer budget,
            # plus header/inactivity and stop margins, before reusing a worker.
            if state and (state['key'] != key or not _alive(state)
                          or time.monotonic() - state.get('started_monotonic', float('-inf'))
                          + timeout + READ_SECONDS + 30 >= RUNTIME_SECONDS):
                self.discard(state)
                state = None
            if state is None:
                if time.monotonic() < self.cooldown:
                    return None
                state = self._start(value, root, config, stamp, binary, environment, rate, key)
                with self.state_lock:
                    self.state = state
            request = urllib.request.Request(state['origin'] + '/' + urllib.parse.quote(relative, safe='/'),
                                             headers={'Authorization': state['authorization']}, method='GET')
            response = _http(request, timeout=READ_SECONDS)
            if response.status != 200 or int(response.headers.get('Content-Length', size)) != size:
                response.close()
                raise OSError('Private read-back response unavailable')
            result = _Process(self, state, response, size)
            retain = True
            return result
        except CleanupPending:
            raise
        except urllib.error.HTTPError as error:
            error.close()
            self.cooldown = time.monotonic() + 60
            self.discard(state or self.state)
            return None
        except Exception:
            self.cooldown = time.monotonic() + 60
            self.discard(state or self.state)
            return None
        finally:
            if not retain:
                self.owner.release()

    def close(self):
        if self.timer:
            self.timer.cancel()
        self.discard(self.state)
        if self.lease is not None:
            os.close(self.lease)
            self.lease = None


MANAGER = Manager()
atexit.register(MANAGER.close)


def open_process(value, relative, size, rate, config, binary, environment, timeout=None):
    """None selects the unchanged one-shot provider read-back path."""
    return MANAGER.open(value, relative, size, rate, config, binary, environment, timeout)


def _worker(private):
    private = Path(private)
    _stamp(private)
    if stat.S_IMODE(private.stat().st_mode) != 0o600:
        raise OSError('Private worker settings unavailable')
    value = json.loads(private.read_text(encoding='utf-8'))
    if tuple(value['stamp']) != _stamp(value['config']):
        raise OSError('Cloud connection changed before worker startup')
    _stamp(value['binary'])
    if not 1 <= value['port'] <= 65535 or type(value['rate']) is not int or not 1 <= value['rate'] <= 1000:
        raise ValueError('Invalid private worker settings')
    environment = {k: v for k, v in os.environ.items() if not k.upper().startswith('RCLONE_')}
    environment.update({k: v for k, v in value['environment'].items() if k in NETWORK_ENV})
    environment.update(RCLONE_USER=value['user'], RCLONE_PASS=value['password'])
    arguments = [value['binary'], '--config', value['config'], '--log-level', 'ERROR',
                 '--buffer-size', '1M', '--multi-thread-streams', '0', '--bwlimit', str(value['rate']) + 'M',
                 '--contimeout', '10s', '--timeout', '60s', '--retries', '2', '--low-level-retries', '2',
                 'serve', 'http', value['root'], '--addr', '127.0.0.1:' + str(value['port']),
                 '--dir-cache-time', '0s', '--poll-interval', '0s', '--vfs-cache-mode', 'off']
    os.execve(value['binary'], arguments, environment)


if __name__ == '__main__':
    import sys
    try:
        if len(sys.argv) != 3 or sys.argv[1] != '--worker':
            raise ValueError('Invalid private worker invocation')
        _worker(sys.argv[2])
    except Exception:
        # A unit journal must never contain credentials, provider URLs or tokens.
        raise SystemExit('Private cloud read-back worker unavailable') from None
