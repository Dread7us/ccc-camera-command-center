"""Bounded cloud copies and independently verified, portable ZIP archives.

Never sync, delete, create an account, weaken provider security, or read secrets
through HTTP. Cloud remotes are explicitly configured on the DVR by its owner.
"""
import configparser
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath

CONFIG = Path('/etc/camera-library/rclone.conf')
PROVIDERS = {'drive': 'Google Drive', 'dropbox': 'Dropbox', 'onedrive': 'Microsoft OneDrive',
             'iclouddrive': 'Apple iCloud Drive', 'box': 'Box', 's3': 'Amazon S3 / compatible',
             'b2': 'Backblaze B2', 'azureblob': 'Microsoft Azure Blob', 'pcloud': 'pCloud',
             'protondrive': 'Proton Drive', 'mega': 'MEGA', 'webdav': 'WebDAV / Nextcloud',
             'sftp': 'SFTP', 'crypt': 'Encrypted cloud remote'}
CAPABILITIES = {'time': 0, 'backends': set()}
FOLDER_LINKS = {}
FOLDER_LINK_LOCK = threading.Lock()
CLOUD_AUTHORIZATION_MESSAGE = ('Cloud authorization expired or was revoked. Reconnect the configured cloud account on the DVR. '
                               'Approved items can resume once the connection succeeds.')


class CloudAuthorizationRequired(OSError):
    def __init__(self):
        super().__init__(CLOUD_AUTHORIZATION_MESSAGE)


def cloud_command_failed(stderr, message):
    # Inspect only for known OAuth rejection markers. Provider diagnostics may
    # contain sensitive request details and must never enter the batch report.
    diagnostic = stderr.lower()
    # Drive also rejects an access token as a structured authError / HTTP 401,
    # without invalid_grant. Treat only those specific credential rejections as
    # account-wide failures; quota, permission and transport errors stay distinct.
    drive_auth_error = re.search(
        rb'(?m)^\s*reason:\s*autherror\s*,\s*message:\s*invalid credentials\s*$', diagnostic)
    drive_unauthorized = re.search(
        rb'\bgoogleapi:\s*error\s+401:\s*(?:invalid credentials\b|request had invalid authentication credentials\b)',
        diagnostic)
    if (b'invalid_grant' in diagnostic or b'token has been expired or revoked' in diagnostic
            or drive_auth_error or drive_unauthorized):
        raise CloudAuthorizationRequired()
    raise OSError(message)


def binary_path():
    bundled = Path('/opt/tcamera-hub/bin/rclone')
    if bundled.is_file() and not bundled.is_symlink() and os.name != 'nt':
        info = bundled.stat()
        if info.st_uid == 0 and not info.st_mode & 0o022:
            return str(bundled)
    return shutil.which('rclone')


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def folder(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 180 or value.startswith(('/', '-', '\\'))
            or not re.fullmatch(r'[A-Za-z0-9_ ./-]+', value) or '..' in value or ':' in value
            or any(x in ('', '.', '..') for x in value.split('/'))):
        raise ValueError('Use a relative cloud folder, such as Camera-Library')
    return value


def remotes():
    """Return names/types only. Tokens, usernames and endpoint secrets stay local."""
    binary = binary_path()
    if binary and (CAPABILITIES['time'] == 0 or time.monotonic() - CAPABILITIES['time'] > 300):
        try:
            response = subprocess.run([binary, 'config', 'providers', '--config', str(CONFIG)], stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, timeout=8, env=environment())
            providers = json.loads(response.stdout) if response.returncode == 0 and len(response.stdout) < 4*1024**2 else []
            CAPABILITIES.update(time=time.monotonic(), backends={p['Name'] for p in providers})
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            CAPABILITIES.update(time=time.monotonic(), backends=set())
    result = dict(installed=bool(binary), remotes=[], providers=[dict(id=k, name=v, available=bool(binary) and k in CAPABILITIES['backends']) for k, v in PROVIDERS.items()],
                  setup='Authorize a cloud remote on the DVR using rclone config --config /etc/camera-library/rclone.conf. Keep that file private (0600). Account passwords and tokens are never entered in this HTTP page.')
    if not binary or not CONFIG.is_file():
        return result
    info = CONFIG.lstat()
    if stat.S_ISLNK(info.st_mode) or os.name != 'nt' and (info.st_mode & 0o077 or info.st_uid not in (0, os.geteuid())):
        result['setup'] = 'Cloud configuration permissions are unsafe; no accounts were loaded.'
        return result
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(CONFIG, encoding='utf-8')
        def cloud_backed(name, seen=()):
            if name in seen or not parser.has_section(name):
                return False
            kind = parser.get(name, 'type', fallback='')
            if kind != 'crypt':
                return kind in PROVIDERS and kind in CAPABILITIES['backends']
            # A crypt wrapper around a local path is not a cloud backup.
            wrapped = parser.get(name, 'remote', fallback='')
            remote = re.match(r'^([A-Za-z0-9_-]{1,48}):', wrapped)
            return bool(remote and cloud_backed(remote[1], (*seen, name)))
        for name in parser.sections():
            kind = parser.get(name, 'type', fallback='')
            if re.fullmatch(r'[A-Za-z0-9_-]{1,48}', name) and kind in PROVIDERS and kind in CAPABILITIES['backends'] and cloud_backed(name):
                result['remotes'].append(dict(id=name, provider=kind, name=PROVIDERS[kind], encrypted=kind == 'crypt'))
    except (OSError, configparser.Error):
        result['setup'] = 'Cloud configuration could not be read. No credentials are exposed.'
    return result


def destination(value):
    if not isinstance(value, dict) or set(value) != {'id', 'name', 'remote', 'folder'}:
        raise ValueError('Invalid cloud destination')
    for key in ('id', 'remote'):
        if not isinstance(value[key], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', value[key]):
            raise ValueError('Invalid destination identifier')
    if not isinstance(value['name'], str) or not 1 <= len(value['name'].strip()) <= 80:
        raise ValueError('Give the destination a short name')
    folder(value['folder'])
    if value['remote'] not in {x['id'] for x in remotes()['remotes']}:
        raise ValueError('Authorize this remote on the DVR first; no account is connected automatically')
    return dict(value, name=value['name'].strip())


def command(*args):
    binary = binary_path()
    if not binary:
        raise OSError('Cloud transfer tool is not installed; originals are retained')
    return [binary, '--config', str(CONFIG), *args, '--contimeout', '10s', '--timeout', '60s', '--retries', '2', '--low-level-retries', '2', '--log-level', 'ERROR']


def environment():
    return {k: v for k, v in os.environ.items() if not k.upper().startswith('RCLONE_')}


def transfer_environment():
    # Keep the host's configured DNS servers and every cloud verification step.
    # A disconnected first LAN resolver must not add five seconds to each new
    # upload/read-back process before its healthy fallback is tried. Two rounds
    # retain DNS retries; existing administrator resolver options take priority.
    result = environment()
    if os.name == 'posix':
        result.setdefault('RES_OPTIONS', 'timeout:1 attempts:2')
    return result


def background_command(*args):
    # Cloud credentials remain local. Bound memory and disk/network pressure;
    # scheduler admission of CPU-heavy ZIP work is handled by the shared pool.
    command_line=command(*args,'--buffer-size','1M','--multi-thread-streams','0')
    if os.name!='nt' and shutil.which('nice'):command_line=[shutil.which('nice'),'-n','15',*command_line]
    if os.name!='nt' and shutil.which('ionice'):command_line=[shutil.which('ionice'),'-c','3',*command_line]
    return command_line


def test_destination(value):
    value = destination(value)
    # Read only; deliberately never emits provider directory names or contents.
    result = subprocess.run(command('lsf', value['remote'] + ':' + value['folder'], '--max-depth', '1'),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=25, env=environment())
    if result.returncode:
        cloud_command_failed(result.stderr, 'Cloud connection or folder is unavailable. Re-authorize on the DVR if necessary; originals are retained.')
    return {'connected': True, 'message': 'Destination is readable. Upload permission and full SHA-256 read-back are checked for each actual transfer.'}


def folder_url(value):
    """Resolve the saved Drive folder's ID without publishing or listing files."""
    value = destination(value)
    remote = next((r for r in remotes()['remotes'] if r['id'] == value['remote']), {})
    if remote.get('provider') != 'drive':
        raise ValueError('Direct folder links are currently available for Google Drive destinations')
    key = value['remote'], value['folder']
    with FOLDER_LINK_LOCK:
        cached = FOLDER_LINKS.get(key)
        if cached and time.monotonic() - cached[0] < 300:
            return cached[1]
    # Some rclone versions synthesize --stat for an fs root without its ID.
    # List only the named directory entry in its immediate parent instead.
    parent, _, leaf = value['folder'].rpartition('/')
    result = subprocess.run(background_command('lsjson', value['remote'] + ':' + parent, '--dirs-only', '--max-depth', '1', '--include', '/' + leaf + '/', '--no-modtime', '--no-mimetype'),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, env=environment())
    if result.returncode or len(result.stdout) > 64 * 1024:
        raise OSError('Could not open the saved cloud folder. Check its connection and try again.')
    try:
        entries = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise ValueError('The cloud folder could not be identified') from None
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        raise ValueError('The cloud folder could not be identified uniquely')
    item = entries[0]
    if item.get('Name') != leaf or item.get('IsDir') is not True or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', str(item.get('ID', ''))):
        raise ValueError('The cloud service did not return a valid folder identifier')
    url = 'https://drive.google.com/drive/folders/' + item['ID']
    with FOLDER_LINK_LOCK:
        if len(FOLDER_LINKS) >= 20:
            FOLDER_LINKS.clear()
        FOLDER_LINKS[key] = time.monotonic(), url
    return url


def cloud_transfer_timeout(size):
    # The configured bandwidth limit is a ceiling, not the speed a connection
    # can deliver. Give each direction a conservative size-based deadline while
    # rclone separately limits network inactivity to 60 seconds.
    return min(4 * 3600, max(300, 120 + 3 * size / (1024 * 1024)))


def cloud_copy(source, target_relative, value, rate, *, progress=None):
    value = destination(value)
    parts = PurePosixPath(target_relative)
    if parts.is_absolute() or '..' in parts.parts or ':' in target_relative or '\\' in target_relative:
        raise ValueError('Unsafe cloud object path')
    target = value['remote'] + ':' + value['folder'] + '/' + target_relative
    size = Path(source).stat().st_size
    expected = sha(source)
    timeout = cloud_transfer_timeout(size)
    if progress is not None:
        progress('uploading', None, size)
    with Path(source).open('rb') as pinned:
        local = str(source) if os.name == 'nt' else '/proc/self/fd/' + str(pinned.fileno())
        descriptor = {} if os.name == 'nt' else {'pass_fds': (pinned.fileno(),)}
        result = subprocess.run(background_command('copyto', local, target, '--copy-links', '--immutable', '--transfers', '1', '--checkers', '1',
                                        '--bwlimit', str(rate) + 'M'), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                timeout=timeout, env=transfer_environment(), **descriptor)
    if result.returncode:
        cloud_command_failed(result.stderr, 'Cloud upload was not confirmed; the DVR original is retained')
    # A separate file prevents stderr from blocking the streamed read-back.
    if progress is not None:
        progress('verifying', 0, size)
        report_after = time.monotonic() + 1
    with tempfile.TemporaryFile() as diagnostic:
        import library_cloud_readback
        process = library_cloud_readback.open_process(value, target_relative, size, rate, CONFIG, binary_path(), transfer_environment(), timeout)
        if process is None:
            process = subprocess.Popen(background_command('cat', target, '--bwlimit', str(rate) + 'M'), stdout=subprocess.PIPE,
                                       stderr=diagnostic, env=transfer_environment())
        timer = threading.Timer(timeout, process.kill); timer.daemon = True; timer.start()
        try:
            h = hashlib.sha256(); count = 0
            while True:
                chunk = process.stdout.read(1024 * 1024)
                if not chunk:
                    break
                count += len(chunk)
                if count > size:
                    raise OSError('Cloud verification size mismatch')
                h.update(chunk)
                if progress is not None and count < size:
                    now = time.monotonic()
                    if now >= report_after:
                        progress('verifying', count, size)
                        report_after = now + 1
            process.wait(timeout=5)
            if process.returncode:
                diagnostic.seek(0)
                cloud_command_failed(diagnostic.read(64 * 1024), 'Cloud read-back failed; the DVR original is retained')
            if count != size or h.hexdigest() != expected or sha(source) != expected:
                raise OSError('Cloud SHA-256 verification failed; the DVR original is retained')
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill(); process.wait(timeout=5)
            process.stdout.close()
    if progress is not None:
        progress('verifying', size, size)
    return dict(path=target_relative, sha=expected, bytes=size, verifiedEpoch=time.time(), destination=value['id'])


def write_zip(target, entries, manifest, *, compress=True):
    """Exact pixels unless a caller explicitly supplies a lossy derivative."""
    if target.exists():
        raise OSError('Archive already exists; refusing an overwrite')
    temporary = target.with_suffix('.partial')
    try:
        expected = {}
        # Photos and MJPEG/H.264 video are already compressed. Offload can store
        # their exact bytes without a CPU-heavy recompression pass on the DVR.
        with zipfile.ZipFile(temporary, 'x', compression=zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED,
                             compresslevel=9 if compress else None, allowZip64=True) as output:
            for name, source, expected_sha in entries:
                if '/' in name or '\\' in name or name in expected or name == 'manifest.json':
                    raise OSError('Unsafe or duplicate archive entry')
                if sha(source) != expected_sha:
                    raise OSError('Source changed before archiving')
                output.write(source, name); expected[name] = expected_sha
            output.writestr('manifest.json', json.dumps(manifest, sort_keys=True))
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip():
                raise OSError('Archive CRC verification failed')
            for name, expected_sha in expected.items():
                h = hashlib.sha256()
                with archive.open(name) as source:
                    for chunk in iter(lambda: source.read(1024 * 1024), b''):
                        h.update(chunk)
                if h.hexdigest() != expected_sha:
                    raise OSError('Archive SHA-256 verification failed')
        for _, source, expected_sha in entries:
            if sha(source) != expected_sha:
                raise OSError('Source changed while archiving')
        with temporary.open('r+b') as source:
            os.fsync(source.fileno())
        os.replace(temporary, target)
        return dict(sha=sha(target), bytes=target.stat().st_size)
    finally:
        temporary.unlink(missing_ok=True)
