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


class Pending(Exception):pass


def video(row, *, interactive=False):
    if not CONFIG.is_file():return None
    query=urllib.parse.urlencode({'camera':row['camera'],'id':row['id'],'tier':'fast','prepare':'1','background':'0' if interactive else '1'})
    try:
        with urllib.request.urlopen('http://127.0.0.1:8098/play?'+query,timeout=4) as response:
            value=json.loads(response.read(16384))
    except (OSError,ValueError) as error:raise Pending('Shared video preparation is reconnecting') from error
    if value.get('state')!='ready':raise Pending('Video pixels queued with the shared media workers')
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
