"""Cached coordinator health and short-lived LAN client recovery hints."""
import copy
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit
import ccc_health_probe as probe
import ccc_camera_inventory


def private_host(value):
    try:
        address=ipaddress.ip_address(value)
        return address.version==4 and address.is_private and not address.is_loopback and not address.is_link_local and not address.is_multicast and not address.is_unspecified
    except ValueError:return False


def choose_origin(config,network):
    """Match a live interface address to an explicitly configured public URL."""
    interfaces=network.get('interfaces',[])
    ordered=sorted((i for i in interfaces if i.get('connected')),key=lambda i:(not i.get('primary'),i.get('type')!='ethernet'))
    for interface in ordered:
        for origin in config.get('publicOrigins',[]):
            if urlsplit(origin).hostname in interface.get('addresses',[]):return origin
    return None


class Health:
    def __init__(self,config):
        self.config=config;self.lock=threading.RLock();self.started=False
        self.state={'status':'starting','sampleEpoch':None,'warnings':[]}
        self.clients={};self.agents={};self.allowed_agents={};self.last_agents_check=0

    def observe_client(self,address,now=None):
        if not private_host(address):return
        now=time.monotonic() if now is None else now
        with self.lock:
            self.clients={k:v for k,v in self.clients.items() if now-v<90}
            self.clients[address]=now
            while len(self.clients)>64:self.clients.pop(min(self.clients,key=self.clients.get))

    def enrolled_agents(self):
        now=time.monotonic()
        with self.lock:
            if now-self.last_agents_check<5:return dict(self.allowed_agents)
            self.last_agents_check=now
        allowed={}
        try:
            path=Path(self.config.get('agentConfig','/etc/camera-storage.json'))
            if path.is_symlink() or path.stat().st_size>262144:raise ValueError('Invalid agent configuration')
            if os.name!='nt' and (path.stat().st_uid!=0 or path.stat().st_mode&0o022):raise ValueError('Untrusted agent configuration')
            data=json.loads(path.read_text())
            for source in data.get('sources',[]):
                host=urlsplit(source.get('url','')).hostname
                if host and private_host(host):allowed[host]=str(source.get('camera') or 'Camera')[:80]
            labels={str(source.get('camera')) for source in data.get('sources',[])}
            for label,origins in self.config.get('agentAliases',{}).items():
                if label not in labels or not isinstance(origins,list):continue
                for origin in origins[:8]:
                    host=urlsplit(origin).hostname
                    if host and private_host(host):allowed[host]=label
            host=urlsplit(self.config['cameraOrigin']).hostname
            if private_host(host):allowed.setdefault(host,'Camera host')
        except (OSError,ValueError,TypeError,KeyError):pass
        with self.lock:self.allowed_agents=allowed
        return dict(allowed)

    def heartbeat(self,address,now=None):
        allowed=self.enrolled_agents()
        if address not in allowed:return None
        now=time.monotonic() if now is None else now
        with self.lock:
            self.agents[address]={'label':allowed[address],'at':now}
            self.clients={k:v for k,v in self.clients.items() if now-v<90}
            peers=[ip for ip,_ in sorted(self.clients.items(),key=lambda item:item[1],reverse=True) if ip!=address][:4]
        return {'version':1,'role':'coordinator-frontend','peers':peers,'intervalSeconds':20}

    def slow(self):
        names=self.config.get('healthServices',[])
        names=[n for n in names if isinstance(n,str) and re.fullmatch(r'[A-Za-z0-9_.@:-]+\.service',n)][:12]
        services=[]
        text=probe.command(['systemctl','show',*names,'--property=Id,ActiveState,SubState,NRestarts,Result']) if names else ''
        for block in (text or '').split('\n\n'):
            fields=dict(s.split('=',1) for s in block.splitlines() if '=' in s)
            if fields.get('Id'):services.append({'name':fields['Id'],'active':fields.get('ActiveState'),'state':fields.get('SubState'),'result':fields.get('Result'),'restarts':int(fields.get('NRestarts','0'))})
        raw=probe.command(['vcgencmd','get_throttled'])
        try:throttling=probe.throttle_flags(int(raw.split('=')[1],16))
        except (AttributeError,ValueError,IndexError):throttling=None
        return {'services':services,'throttling':throttling,'serviceSampleEpoch':time.time()}

    def loop(self):
        previous=None;last_slow=0;slow={};last_addresses=0;addresses={}
        while True:
            began=time.monotonic()
            try:
                if began-last_slow>=15:slow=self.slow();last_slow=began
                if began-last_addresses>=5:
                    rows=json.loads(probe.command(['ip','-j','-4','addr']) or '[]')
                    addresses={row['ifname']:[a['local'] for a in row.get('addr_info',[]) if a.get('scope')=='global'] for row in rows}
                    last_addresses=began
                state,previous=probe.sample(previous,storage=self.config.get('systemStorage','/'))
                for interface in state['network']['interfaces']:interface['addresses']=addresses.get(interface['name'],[])
                primary=state['network'].get('primary',{})
                primary['addresses']=addresses.get(primary.get('name'),[])
                state.update(slow)
                if self.config.get('cameraInventory'):
                    state['cameraInputs']=ccc_camera_inventory.read_snapshot(self.config['cameraInventory'])
                archive=self.config.get('archiveMount')
                if archive and os.path.ismount(archive):
                    disk=shutil.disk_usage(archive);state['archive']={'available':True,'totalBytes':disk.total,'usedBytes':disk.used,'freeBytes':disk.free}
                else:state['archive']={'available':False}
                state['warnings']=[warning.replace('storage free','system storage free') for warning in probe.warnings(state)]
                state['coordinator']={'label':self.config.get('healthLabel','Coordinator'),'hostname':os.uname().nodename,'origins':self.config['publicOrigins'],'preferredOrigin':choose_origin(self.config,state['network'])}
                with self.lock:self.state=state
            except Exception:
                with self.lock:self.state.update(status='unavailable',warnings=['Coordinator health is temporarily unavailable; previous values may be stale'])
            time.sleep(max(.25,2-(time.monotonic()-began)))

    def snapshot(self):
        with self.lock:
            if not self.started:
                self.started=True;threading.Thread(target=self.loop,daemon=True,name='coordinator-health').start()
            state=copy.deepcopy(self.state);now=time.monotonic()
            state['networkRecovery']={'agents':[{'label':row['label'],'ageSeconds':round(now-row['at'],1)} for row in self.agents.values() if now-row['at']<120]}
        state['sampleAgeSeconds']=round(max(0,time.time()-state['sampleEpoch']),1) if state.get('sampleEpoch') else None
        return state
