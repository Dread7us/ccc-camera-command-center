"""Private source-local DVR client; finished-file imports remain independent."""
import json
from pathlib import PurePosixPath
import re
import time
import urllib.parse
import urllib.request
import urllib.error


def source(config, camera):
    return next((entry for entry in config.get('sources', [])
                 if entry.get('camera') == camera and entry.get('bufferedVideo') is True), None)


def request(base, action='', body=None, job=''):
    url = base.rstrip('/') + '/storage/buffered' + action
    if job:
        url += '?id=' + urllib.parse.quote(job, safe='')
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={'Content-Type': 'application/json', 'User-Agent': 'T-Camera-DVR/1'})
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.loads(response.read(64 * 1024))
    except urllib.error.HTTPError as error:
        try:
            reason = str(json.loads(error.read(8192)).get('error') or 'Local recording unavailable')
        except (ValueError, AttributeError):
            reason = 'Local recording unavailable'
        if error.code in (400, 403, 404, 409):
            raise ValueError(reason) from error
        raise OSError(reason) from error


def record(base, body, keep_recording, progress, timeout=None):
    """Retries always address the SAME durable job, never replay a new start."""
    deadline = time.monotonic() + (timeout or body['seconds'] * 1.15 + 90)
    acknowledged = False
    stopping = False
    last_error = ''
    while time.monotonic() < deadline:
        try:
            if not acknowledged:
                state = request(base, body=body)
                acknowledged = True
            else:
                state = request(base, job=body['id'])
            if state.get('id') != body['id'] or state.get('request') != body:
                raise ValueError('Local recording identity did not match its request')
            progress(state)
            if state['state'] in ('complete', 'archived'):
                return state
            if state['state'] == 'error':
                raise ValueError(state.get('error') or 'Local recording failed; partial retained')
            if not keep_recording() and not stopping:
                request(base, '/stop', {'id': body['id']})
                stopping = True
            last_error = ''
        except ValueError:
            raise
        except OSError as error:
            # A network interruption cannot terminate a source-local capture.
            last_error = str(error)
        time.sleep(.5)
    raise OSError('Local recording status could not be confirmed; source files retained: ' + last_error[:120])


def item_camera(config, host_camera, item):
    if not source(config, host_camera) or not item.get('bufferJob'):
        return host_camera
    camera = str(item.get('camera', ''))
    if not re.fullmatch(r'[a-z0-9_-]{1,40}', camera):
        raise ValueError('Invalid buffered recording archive identity')
    return camera


def acknowledge(db, base, item, external, digest):
    """Read-back both indexed copies before allowing source spool release."""
    job = item.get('bufferJob')
    if not isinstance(job, str) or not re.fullmatch(r'[a-f0-9]{32}', job):
        return False
    state = request(base, job=job)
    if state.get('state') != 'complete':
        return False
    camera = state['request']['archiveCameraId']
    files = state.get('files', [])
    if len(files) != 2:
        return False
    with external() as root:
        for entry in files:
            row = db.execute('SELECT * FROM files WHERE camera=? AND id=?', (camera, entry['id'])).fetchone()
            if not row or any(row[key] != entry[key] for key in ('name', 'bytes', 'mtime', 'sha')):
                return False
            rel = PurePosixPath(row['path'])
            if rel.is_absolute() or '..' in rel.parts:
                return False
            if any((root.joinpath(*rel.parts[:i])).is_symlink() for i in range(1, len(rel.parts) + 1)):
                return False
            path = root.joinpath(*rel.parts)
            if not path.is_file() or path.stat().st_size != entry['bytes'] or digest(path) != entry['sha']:
                return False
        request(base, '/ack', {'id': job, 'files': files})
    return True
