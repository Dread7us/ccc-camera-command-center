"""Bounded read-only Linux health sampler. HTTP callers only copy cached data."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import viewer_sessions

LOCK = threading.Lock()
STATE = {'status':'starting','sampleEpoch':None,'warnings':[]}
STARTED = False


def cpu_delta(before, after):
    delta=[b-a for a,b in zip(before[:8],after[:8])]
    total=sum(delta)
    if total<=0 or any(x<0 for x in delta): return None,None
    return round(100*(total-delta[3]-delta[4])/total,1),round(100*delta[4]/total,1)


def memory_values(text):
    fields={line.split(':')[0]:int(line.split()[1])*1024 for line in text.splitlines() if ':' in line and len(line.split())>=2}
    total=fields.get('MemTotal');available=fields.get('MemAvailable')
    return {'totalBytes':total,'availableBytes':available,
            'usedBytes':max(0,total-available) if total is not None and available is not None else None,
            'swapTotalBytes':fields.get('SwapTotal'),'swapFreeBytes':fields.get('SwapFree')}


def throttle_flags(value):
    names=['Undervoltage','CPU frequency capped','Throttling','Soft temperature limit']
    return {'raw':hex(value),'current':[n for i,n in enumerate(names) if value&(1<<i)],
            'sinceBoot':[n for i,n in enumerate(names) if value&(1<<(i+16))]}


def command(args):
    try:
        p=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=1)
        return p.stdout.strip() if p.returncode==0 else None
    except (OSError,subprocess.TimeoutExpired): return None


def slow_metrics():
    raw=command(['vcgencmd','get_throttled'])
    try: throttle=throttle_flags(int(raw.split('=')[1],16))
    except (AttributeError,ValueError,IndexError): throttle=None
    names=['tcamera-hub.service','tcamera-companion.service','tcamera-coral.service']
    result=command(['systemctl','show',*names,'--property=Id,ActiveState,SubState,NRestarts,Result'])
    services=[]
    for block in (result or '').split('\n\n'):
        fields=dict(line.split('=',1) for line in block.splitlines() if '=' in line)
        if fields.get('Id'):
            services.append({'name':fields['Id'],'active':fields.get('ActiveState'),
                             'state':fields.get('SubState'),'result':fields.get('Result'),'restarts':int(fields.get('NRestarts','0'))})
    return {'throttling':throttle,'services':services,'serviceSampleEpoch':time.time()}



def _read_text(path):
    try:
        return Path(path).read_text().strip()
    except Exception:
        return ''


def _network_default_iface():
    output = command(['ip', 'route', 'show', 'default']) or ''
    for line in output.splitlines():
        parts = line.split()
        if 'dev' in parts:
            try:
                return parts[parts.index('dev') + 1]
            except Exception:
                pass
    return ''


def _wifi_link(interface):
    info = {'ssid': '', 'signalDbm': None, 'signalPercent': None, 'txBitrateMbps': None}
    output = command(['iw', 'dev', interface, 'link']) or ''
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith('SSID:'):
            info['ssid'] = line.split(':', 1)[1].strip()
        elif line.startswith('signal:'):
            try:
                dbm = float(line.split(':', 1)[1].split()[0])
                info['signalDbm'] = dbm
                info['signalPercent'] = max(0, min(100, int(round((dbm + 90) * 100 / 55))))
            except Exception:
                pass
        elif line.startswith('tx bitrate:'):
            try:
                info['txBitrateMbps'] = float(line.split(':', 1)[1].split()[0])
            except Exception:
                pass
    if info['signalPercent'] is None:
        # Health reads must not trigger an off-channel Wi-Fi scan.
        output = command(['nmcli', '-t', '-g', 'IN-USE,SIGNAL,SSID', 'dev', 'wifi', 'list', '--rescan', 'no', 'ifname', interface]) or ''
        for raw in output.splitlines():
            parts = raw.split(':')
            if len(parts) >= 2 and parts[0] == '*':
                try:
                    info['signalPercent'] = int(parts[1])
                except Exception:
                    pass
                if len(parts) >= 3 and not info['ssid']:
                    info['ssid'] = parts[2]
                break
    return info


def network_snapshot():
    default_iface = _network_default_iface()
    interfaces = []
    for item in sorted(Path('/sys/class/net').iterdir() if Path('/sys/class/net').exists() else []):
        name = item.name
        if name == 'lo':
            continue
        operstate = _read_text(item / 'operstate') or 'unknown'
        carrier = _read_text(item / 'carrier') == '1'
        is_wifi = (item / 'wireless').exists()
        kind = 'wifi' if is_wifi else 'ethernet'
        entry = {'name': name, 'type': kind, 'state': operstate, 'connected': bool(carrier or operstate == 'up'), 'primary': name == default_iface}
        speed_text = _read_text(item / 'speed')
        try:
            speed = int(speed_text)
            if speed > 0:
                entry['speedMbps'] = speed
        except Exception:
            pass
        if is_wifi:
            entry.update(_wifi_link(name))
        interfaces.append(entry)
    primary = next((x for x in interfaces if x.get('primary')), None) or next((x for x in interfaces if x.get('connected')), None)
    return {'primary': primary or {'type': 'offline', 'name': '', 'connected': False}, 'interfaces': interfaces, 'sampleEpoch': time.time()}


def sample(previous=None, root=Path('/proc'), storage='/var/lib/tcamera-hub'):
    counters=list(map(int,(root/'stat').read_text().splitlines()[0].split()[1:9]))
    cpu,wait=cpu_delta(previous,counters) if previous else (None,None)
    memory=memory_values((root/'meminfo').read_text())
    disk=shutil.disk_usage(storage)
    try: temp=int(Path('/sys/class/thermal/thermal_zone0/temp').read_text())/1000
    except (OSError,ValueError): temp=None
    load=list(os.getloadavg());cores=os.cpu_count() or 1
    return {'status':'ready','sampleEpoch':time.time(),'cpuPercent':cpu,'ioWaitPercent':wait,
            'cpuCores':cores,'load':load,'temperatureC':temp,'memory':memory,
            'storage':{'totalBytes':disk.total,'usedBytes':disk.used,'freeBytes':disk.free},
            'uptimeSeconds':float((root/'uptime').read_text().split()[0]), 'network': network_snapshot()},counters


def warnings(s):
    items=[]
    if (s.get('temperatureC') or 0)>=80:items.append('High CPU temperature; cooling may limit performance')
    if (s.get('cpuPercent') or 0)>=90:items.append('CPU busy above 90%')
    if (s.get('ioWaitPercent') or 0)>=15:items.append('High storage I/O wait')
    m=s.get('memory',{});d=s.get('storage',{})
    if m.get('totalBytes') and m.get('availableBytes',m['totalBytes'])<m['totalBytes']*.1:items.append('Less than 10% RAM available')
    if d.get('totalBytes') and d['freeBytes']<d['totalBytes']*.1:items.append('Less than 10% storage free')
    net=(s.get('network') or {}).get('primary') or {}
    if net.get('type')=='wifi' and isinstance(net.get('signalPercent'), int) and net.get('signalPercent') < 45:items.append('Weak Wi-Fi signal; antenna or Ethernet recommended')
    for flag in (s.get('throttling') or {}).get('current',[]):items.append(flag+' active')
    for svc in s.get('services',[]):
        if svc.get('result')=='exec-condition':items.append(svc['name'].replace('.service','')+': hardware guard skipped analysis; accelerator unavailable (not a crash)')
        if svc.get('active') in ('failed','activating'):items.append(svc['name'].replace('.service','')+' '+svc['state'])
        if svc.get('recentRestarts',0)>0:items.append(svc['name'].replace('.service','')+' restarted '+str(svc['recentRestarts'])+' times since previous service sample')
    return items


def loop():
    previous=None;slow={};last=0;old_restarts={}
    while True:
        started=time.monotonic()
        try:
            if started-last>=15:
                slow=slow_metrics();last=started
                for svc in slow['services']:
                    svc['recentRestarts']=max(0,svc['restarts']-old_restarts.get(svc['name'],svc['restarts']))
                    old_restarts[svc['name']]=svc['restarts']
            s,previous=sample(previous);s.update(slow);s['warnings']=warnings(s)
            with LOCK:STATE.clear();STATE.update(s)
        except Exception:
            with LOCK:STATE['status']='unavailable';STATE['warnings']=['Health sampler unavailable; previous values may be stale']
        time.sleep(max(.2,2-(time.monotonic()-started)))


def snapshot():
    global STARTED
    with LOCK:
        if not STARTED:
            STARTED=True
            threading.Thread(target=loop,daemon=True,name='health-sampler').start()
        result=copy.deepcopy(STATE)
    result['sampleAgeSeconds']=round(max(0,time.time()-result['sampleEpoch']),1) if result['sampleEpoch'] else None
    result['viewers'] = viewer_sessions.REGISTRY.snapshot()
    return result
