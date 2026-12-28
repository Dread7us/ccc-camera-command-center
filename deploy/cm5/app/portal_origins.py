"""Optional administrator-owned CCC browser origins; never wildcard CORS."""
import ipaddress
import json
import os
from pathlib import Path
import time
import threading
from urllib.parse import urlsplit

CONFIG=Path('/etc/camera-portal-origins.json')
_checked=0.0
_origins=frozenset()
_lock=threading.Lock()


def validate(values):
    if not isinstance(values,list) or len(values)>8:raise ValueError('Invalid CCC origins')
    result=set()
    for value in values:
        if not isinstance(value,str):raise ValueError('Invalid origin')
        p=urlsplit(value)
        if (p.scheme not in ('http','https') or not p.hostname or p.username or p.password
                or p.path or p.query or p.fragment or not ipaddress.ip_address(p.hostname).is_private):
            raise ValueError('An exact private browser origin is required')
        if p.port is not None and not 1<=p.port<=65535:raise ValueError('Invalid port')
        result.add(value)
    return frozenset(result)


def allowed(value):
    global _checked,_origins
    # Publish the validated allowlist and timestamp together. Concurrent stream
    # requests must never observe an empty cache during a successful refresh.
    with _lock:
        now=time.monotonic()
        if now-_checked>5:
            origins=frozenset()
            try:
                fd=os.open(CONFIG,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
                with os.fdopen(fd,'rb') as stream:
                    info=os.fstat(stream.fileno())
                    if info.st_size>4096 or (os.name!='nt' and (info.st_uid!=0 or info.st_mode&0o022)):
                        raise ValueError('Origins must be administrator controlled')
                    data=json.load(stream)
                if data.get('version')!=1:raise ValueError('Invalid origins version')
                origins=validate(data['origins'])
            except (OSError,ValueError,TypeError,KeyError):pass
            _origins=origins
            _checked=now
        return isinstance(value,str) and value in _origins
