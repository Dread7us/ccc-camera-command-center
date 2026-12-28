"""Bounded cloud-offload working space, independent of capture's 2 GiB floor.

Admission never authorizes original removal. The existing exact source checks,
full cloud read-back and journaled final removal remain mandatory.
"""
import json
import os
import shutil
import stat
from pathlib import Path

GIB=1024**3
EMERGENCY_FLOOR=GIB
MAX_WORKING_BYTES=256*1024**2
ZIP_OVERHEAD=16*1024**2


def pinned_directory(root):
    """Accept external()'s live directory FD, never an arbitrary symlink."""
    try:
        if not root.is_symlink():return root.is_dir()
        if root.parent!=Path('/proc/self/fd') or not root.name.isdecimal():return False
        opened=os.fstat(int(root.name));current=root.stat()
        return (stat.S_ISDIR(opened.st_mode)
                and (opened.st_dev,opened.st_ino)==(current.st_dev,current.st_ino))
    except (OSError,ValueError):return False


def admission(ns, root, target, rule, entries, manifest, normal_required, destinations, verify):
    """Return a bounded emergency budget only after real provider verification."""
    if (rule.get('action')!='cloud_offload' or rule.get('format') not in ('original','zip')
            or type(normal_required) is not int or normal_required<=0):
        return None
    guard=ns.get('library_space_guard')
    if guard is None:return None
    settings=guard.settings()
    if (settings.get('enabled') is not True or settings.get('destination')!=rule.get('destination')
            or type(settings.get('minimumFreeGiB')) is not int or settings['minimumFreeGiB']<1):
        return None
    cache=Path(ns['PLAY_CACHE'])
    if (not pinned_directory(root) or target.is_symlink() or target.exists()
            or root.stat().st_dev!=target.parent.stat().st_dev
            or root.stat().st_dev!=cache.stat().st_dev):
        return None
    # cloud_offload uses ZIP_STORED, so the exact member sizes plus the same
    # manifest/overhead ceiling enforced by the receiver bound the whole file.
    required=(sum(source.stat().st_size for _,source,_ in entries)
              +len(json.dumps(manifest,sort_keys=True).encode())+ZIP_OVERHEAD)
    if required>MAX_WORKING_BYTES:return None
    normal_floor=max(2*GIB,int(ns['CFG'].get('reserveBytes',2*GIB)))
    available=shutil.disk_usage(root).free
    if not EMERGENCY_FLOOR+required<=available<normal_floor+normal_required:return None
    selected=[value for value in destinations if value.get('id')==rule['destination']]
    if len(selected)!=1:return None
    # Readable destination is necessary, never sufficient for local removal.
    # Expiration after this check is handled by cloud_copy's unchanged strict
    # upload/read-back and the persistent account-reconnect notification.
    checked=verify(selected[0])
    if not isinstance(checked,dict) or checked.get('connected') is not True:return None
    return dict(bytes=required,reserve=EMERGENCY_FLOOR)
