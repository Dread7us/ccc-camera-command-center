"""Optional LAN heartbeat: repair neighbor discovery without resetting cameras."""
import ipaddress
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlsplit
import portal_origins

CONFIG=Path('/etc/camera-portal-origins.json')
LOCK=threading.Lock()
STATE={'enabled':False,'lastSuccessEpoch':None,'peers':0}
STARTED=False


def configured_origins():
    try:
        fd=os.open(CONFIG,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size>4096 or (os.name!='nt' and (info.st_uid!=0 or info.st_mode&0o022)):return []
            data=json.load(f)
        if data.get('version')!=1:return []
        valid=portal_origins.validate(data['origins'])
        return list(dict.fromkeys(value for value in data['origins'] if value in valid))[:4]
    except (OSError,ValueError,TypeError,KeyError):return []


def local_networks():
    try:
        p=subprocess.run(['ip','-j','-4','addr','show','scope','global'],capture_output=True,text=True,timeout=2,check=True)
        return [ipaddress.ip_network(a['local']+'/'+str(a['prefixlen']),strict=False) for row in json.loads(p.stdout) if 'UP' in row.get('flags',[]) for a in row.get('addr_info',[]) if 8<=a.get('prefixlen',0)<=30]
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):return []


def valid_peer(value,networks):
    try:
        ip=ipaddress.ip_address(value)
        return (ip.version==4 and ip.is_private and not ip.is_loopback and not ip.is_link_local and not ip.is_multicast
                and any(ip in network and ip not in (network.network_address,network.broadcast_address) for network in networks))
    except (ValueError,TypeError):return False


def fetch(origin):
    request=urllib.request.Request(origin+'/ccc/agent-heartbeat',headers={'User-Agent':'CCC-LAN-Heartbeat/1','Accept':'application/json'})
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args):return None
    with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(request,timeout=2) as response:
        body=response.read(8193)
        if response.status!=200 or len(body)>8192:raise ValueError('Invalid coordinator reply')
    result=json.loads(body)
    if result.get('version')!=1 or result.get('role')!='coordinator-frontend' or not isinstance(result.get('peers'),list):raise ValueError('Invalid coordinator identity')
    return result


def ping(peer):
    command=shutil.which('ping')
    if not command:return
    try:subprocess.run([command,'-n','-c','1','-W','1',peer],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=2,check=False)
    except (OSError,subprocess.SubprocessError):pass


def cycle(origins,networks,request=fetch,send_ping=ping):
    peers=set();connected=[]
    for origin in origins[:4]:
        try:
            data=request(origin);connected.append(origin)
            for peer in data['peers'][:4]:
                if valid_peer(peer,networks):peers.add(str(ipaddress.ip_address(peer)))
            break
        except (OSError,ValueError,KeyError,TypeError):continue
    for peer in sorted(peers)[:4]:send_ping(peer)
    return {'enabled':bool(origins),'lastSuccessEpoch':time.time() if connected else None,'peers':min(4,len(peers)),'coordinators':len(connected)}


def loop():
    previous=None
    while True:
        began=time.monotonic()
        result=cycle(configured_origins(),local_networks())
        with LOCK:
            if result['lastSuccessEpoch'] is None:result['lastSuccessEpoch']=STATE.get('lastSuccessEpoch')
            STATE.update(result)
        online=result.get('coordinators',0)>0
        if online!=previous:
            print('CCC network heartbeat: '+('coordinator reachable' if online else 'waiting for coordinator; camera capture continues'),flush=True)
            previous=online
        time.sleep(max(1,20-(time.monotonic()-began)))


def start():
    global STARTED
    with LOCK:
        if STARTED or not configured_origins():return
        STARTED=True
        threading.Thread(target=loop,daemon=True,name='ccc-lan-heartbeat').start()


def snapshot():
    with LOCK:return dict(STATE)
