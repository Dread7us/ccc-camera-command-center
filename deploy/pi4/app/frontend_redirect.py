"""Optional, root-configured retired-homepage redirect; camera APIs stay local."""
import json
import os
from pathlib import Path
import stat
from urllib.parse import urlsplit,parse_qs
import portal_origins

CONFIG=Path('/etc/ccc-homepage.json')
PAGES=('/', '/recordings', '/coral-queue', '/library-workflows')


def destination(path):
    parsed=urlsplit(path)
    if parsed.path not in PAGES or parsed.scheme or parsed.netloc:return None
    query=parse_qs(parsed.query)
    if parsed.path=='/' and any(key in query for key in ('camera','camera-page','monitor-embed','device-view','kiosk-build')):return None
    try:
        fd=os.open(CONFIG,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_size>1024 or
                    (os.name!='nt' and (info.st_uid!=0 or info.st_mode&0o022))):return None
            data=json.load(stream)
        if data.get('version')!=1:return None
        target=data['origin'];portal_origins.validate([target])
        return target+parsed.path+('?' + parsed.query if parsed.query else '')
    except (OSError,ValueError,TypeError,KeyError):return None
