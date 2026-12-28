"""Let the shared CPU pool prepare video pixels; TPU inference stays on Coral."""
import json
import sqlite3
from contextlib import closing
import media_orientation
from pathlib import Path
import re
import urllib.parse
import urllib.request

CONFIG=Path('/etc/camera-workload-pool.json')
CACHE=Path('/var/lib/camera-storage/video-playback')


class Pending(Exception):
    def __init__(self, message, *, working_space=False):
        super().__init__(message)
        self.working_space = working_space is True


def original_fallback_available(row, catalog_path):
    """Do not sample in parallel with an already admitted exact preview job."""
    try:
        path = Path(catalog_path).with_name('workload.sqlite')
        if path.is_symlink() or not path.is_file():
            return False
        with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=ro',
                                     uri=True, timeout=.25)) as db:
            records = db.execute("SELECT metadata FROM jobs WHERE camera=? AND id=? AND tier='fast' "
                                 "AND state IN ('queued','running') LIMIT 65",
                                 (row['camera'], row['id'])).fetchall()
        if len(records) > 64:
            return False
        for (raw,) in records:
            metadata = json.loads(raw)
            if (not isinstance(metadata, dict)
                    or not isinstance(metadata.get('sha'), str)
                    or not re.fullmatch(r'[a-f0-9]{64}', metadata['sha'])
                    or type(metadata.get('bytes')) is not int or metadata['bytes'] <= 0
                    or not isinstance(metadata.get('mtime'), str)
                    or not re.fullmatch(r'\d+(?:\.\d+)?', metadata['mtime'])):
                return False
            if (metadata.get('sha') == row['sha'] and metadata.get('bytes') == int(row['bytes'])
                    and str(metadata.get('mtime')) == str(row['mtime'])):
                return False
        return True
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def video(row, *, interactive=False):
    if not CONFIG.is_file():return None
    query=urllib.parse.urlencode({'camera':row['camera'],'id':row['id'],'tier':'fast','prepare':'1','background':'0' if interactive else '1'})
    try:
        with urllib.request.urlopen('http://127.0.0.1:8098/play?'+query,timeout=4) as response:
            value=json.loads(response.read(16384))
    except (OSError,ValueError) as error:raise Pending('Shared video preparation is reconnecting') from error
    if value.get('state')!='ready':
        # This specific admission gate runs before probing or enqueueing a
        # derivative. It is safe to use bounded original-frame analysis instead;
        # queued jobs, connection errors and other busy states must not do both.
        working_space = (value.get('state') == 'busy'
                         and isinstance(value.get('message'), str)
                         and value['message'].startswith('Automatic previews are waiting for DVR working space'))
        raise Pending('Waiting for DVR working space' if working_space else
                      'Video pixels queued with the shared media workers', working_space=working_space)
    name=value.get('cacheFile','')
    if not re.fullmatch(re.escape(row['id'])+r'\.[a-f0-9]{20}\.fast\.mp4',name):
        raise ValueError('Invalid shared preview revision')
    path=CACHE/name
    if not path.is_file() or path.is_symlink():raise Pending('Shared preview is not available yet')
    return path


def cached_video(row, source, catalog_path):
    """Read an existing exact-revision preview without queue or HTTP changes."""
    if not CONFIG.is_file():
        raise Pending('Shared preview preparation is not configured')
    try:
        with closing(sqlite3.connect(Path(catalog_path).resolve().as_uri() + '?mode=ro',
                                     uri=True, timeout=2)) as db:
            saved = db.execute(
                'SELECT source_sha,source_bytes,source_mtime,payload '
                'FROM media_orientation WHERE camera=? AND id=?',
                (row['camera'], row['id'])).fetchone()
        if (not saved or (saved[0], saved[1], saved[2]) !=
                (row['sha'], row['bytes'], row['mtime'])):
            raise Pending('Exact preview orientation is not available yet')
        profile = json.loads(saved[3])
        if not isinstance(profile, dict) or profile.get('available') is not True:
            raise Pending('Exact preview orientation is not available yet')
        media_orientation.normalize(profile)  # Validate, retaining the full key profile.
        key = row['id'] + '.' + media_orientation.signature(
            {'profile': profile, 'sha': row['sha'], 'bytes': row['bytes'],
             'mtime': row['mtime']})
        target = CACHE / (key + '.fast.mp4')
        source_stat = Path(source).stat()
        if (CACHE.is_symlink() or target.is_symlink() or not target.is_file()
                or target.stat().st_size <= 0 or source_stat.st_size != int(row['bytes'])
                or target.stat().st_mtime_ns < source_stat.st_mtime_ns):
            raise Pending('Exact preview is not available yet')
        return target
    except (OSError, ValueError, TypeError, sqlite3.Error) as error:
        raise Pending('Exact preview is not available yet') from error
