"""Camera-free CCC frontend. Static UI and local Library; explicit camera agent.

No camera initialization, recording, network management or catalog ownership.
The TLS admin relay retains the existing authenticated camera-admin controller.
"""
import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import ssl
import socket
import sys
import urllib.parse
sys.path.insert(0,str(Path(__file__).resolve().parent))
import ccc_system_health
import preview_relay

CONFIG=Path('/etc/ccc-frontend.json')
ALIASES={'/':'index.html','/recordings':'storage.html','/coral-queue':'coral_queue.html',
         '/library-workflows':'library_workflows.html','/monitor/health-ui.js':'health_ui.js',
         '/monitor/viewer-presence.js':'viewer_presence.js'}
RESPONSE_HEADERS={'content-type','content-length','content-range','accept-ranges',
                  'content-disposition','x-content-sha256','set-cookie','www-authenticate',
                  'content-security-policy','x-content-type-options','referrer-policy','vary'}


def origin(value,tls=False):
    parsed=urllib.parse.urlsplit(value)
    if (parsed.scheme!=('https' if tls else 'http') or not parsed.hostname or parsed.username
            or parsed.password or parsed.path not in ('','/') or parsed.query or parsed.fragment):
        raise ValueError('Expected an explicit LAN service origin')
    address=ipaddress.ip_address(parsed.hostname)
    if not (address.is_private or address.is_loopback):raise ValueError('LAN service required')
    if parsed.port is not None and not 1<=parsed.port<=65535:raise ValueError('Invalid service port')
    return value.rstrip('/')


def validate(config):
    if config.get('version')!=1:raise ValueError('Invalid frontend configuration')
    for key in ('cameraOrigin','backendOrigin'):origin(config[key])
    origin(config['adminOrigin'],tls=True)
    if not 1<=len(config['publicOrigins'])<=8:raise ValueError('Explicit frontend origins required')
    for item in config['publicOrigins']+config.get('legacyOrigins',[]):origin(item)
    if not Path(config['web']).is_absolute():raise ValueError('Absolute asset directory required')
    if not isinstance(config.get('sharedPreview',False),bool):raise ValueError('Invalid shared-preview setting')
    if not isinstance(config.get('nativePreview',False),bool):raise ValueError('Invalid native-preview setting')
    selected=config.get('sharedPreviewCameras')
    if selected is not None and (not isinstance(selected,list) or not 1<=len(selected)<=64
            or any(not isinstance(item,dict) or set(item)!={'node','cameraId'}
                   or any(not isinstance(item.get(key),str) or not preview_relay.IDENTITY.fullmatch(item[key]) for key in ('node','cameraId')) for item in selected)):
        raise ValueError('Invalid shared-preview camera selection')
    return config


class Server(ThreadingHTTPServer):
    daemon_threads=True
    request_queue_size=64
    def __init__(self,address,config,*,admin=False,inherited_socket=None):
        self.config=validate(config);self.admin=admin
        self.web=Path(config['web']);self.upstream_tls=None
        self.health=ccc_system_health.Health(config) if config.get('systemHealth') and not admin else None
        self.preview_relay=preview_relay.Relay(preview_relay.Resolver(config['backendOrigin'],allow_native=config.get('nativePreview') is True)) if config.get('sharedPreview') is True and not admin else None
        if admin:
            self.upstream_tls=ssl.create_default_context(cafile=config['adminCA'])
            # The exact enrolled leaf is a trust anchor, even when issued by
            # the appliance's private CA. Expiry and hostname checks still run.
            self.upstream_tls.verify_flags|=ssl.VERIFY_X509_PARTIAL_CHAIN
        super().__init__(address,Handler,bind_and_activate=inherited_socket is None)
        if inherited_socket is not None:
            self.socket.close();self.socket=inherited_socket
            self.server_address=self.socket.getsockname();self.server_name='CCC';self.server_port=self.server_address[1]

    def server_close(self):
        if self.preview_relay:self.preview_relay.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*_):pass
    def reply(self,code,body,kind='application/json',headers=()):
        if not isinstance(body,bytes):body=json.dumps(body).encode()
        self.send_response(code);self.send_header('Content-Type',kind)
        self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff');self.send_header('Connection','close')
        for key,value in headers:self.send_header(key,value)
        self.end_headers();self.close_connection=True
        if self.command!='HEAD':self.wfile.write(body)

    def request_origin(self):
        scheme='https' if self.server.admin else 'http'
        value=scheme+'://'+self.headers.get('Host','')
        allowed={x.replace('http://','https://',1)+':8443' for x in self.server.config['publicOrigins']} if self.server.admin else set(self.server.config['publicOrigins'])
        if value not in allowed:raise ValueError('Unknown frontend address')
        return value

    def proxy(self,target,path):
        connection=None;started=False
        try:
            public=self.request_origin()
            body=None
            if self.command=='POST':
                if self.headers.get('Origin')!=public or self.headers.get('Transfer-Encoding'):
                    return self.reply(403,{'error':'Same-site request required'})
                length=int(self.headers.get('Content-Length','0'))
                if not 0<=length<=256*1024:return self.reply(413,{'error':'Request too large'})
                self.connection.settimeout(10);body=self.rfile.read(length)
                if len(body)!=length:raise ValueError('Incomplete request')
            parsed=urllib.parse.urlsplit(target)
            headers={key:self.headers[key] for key in ('Content-Type','Cookie','Range','If-Range','User-Agent') if self.headers.get(key)}
            if self.server.admin and self.headers.get('X-CSRF-Token'):
                headers['X-CSRF-Token']=self.headers['X-CSRF-Token']
            if self.headers.get('Origin'):
                headers['Origin']=target if self.server.admin else public
            headers['X-Forwarded-Host']=parsed.netloc if self.server.admin else self.headers['Host']
            headers['Connection']='close'
            connection=(http.client.HTTPSConnection(parsed.hostname,parsed.port,timeout=30,context=self.server.upstream_tls)
                        if parsed.scheme=='https' else http.client.HTTPConnection(parsed.hostname,parsed.port,timeout=30))
            connection.request(self.command,path,body=body,headers=headers);response=connection.getresponse()
            self.send_response(response.status);started=True
            for key,value in response.getheaders():
                if key.lower() in RESPONSE_HEADERS:self.send_header(key,value)
            location=response.getheader('Location')
            if location:
                # Relative application redirects and the backend's validated
                # Google Drive folder link remain redirects, never server fetches.
                if location.startswith('/') and not location.startswith('//'):self.send_header('Location',location)
                elif path.startswith('/lifecycle/folder') and re.fullmatch(r'https://drive\.google\.com/drive/folders/[A-Za-z0-9_-]{1,256}',location):self.send_header('Location',location)
            self.send_header('Cache-Control','no-store');self.send_header('Connection','close')
            self.end_headers();self.close_connection=True
            if self.command!='HEAD':
                while True:
                    chunk=response.read1(65536)
                    if not chunk:break
                    self.wfile.write(chunk);self.wfile.flush()
        except (BrokenPipeError,ConnectionResetError):self.close_connection=True
        except (OSError,ValueError,http.client.HTTPException):
            if not started:self.reply(503,{'error':'Service reconnecting. Camera originals are preserved.'})
            else:self.close_connection=True
        finally:
            if connection:connection.close()

    def do_GET(self):
        try:
            self.request_origin()
            if self.server.admin:return self.proxy(self.server.config['adminOrigin'],self.path)
            parsed=urllib.parse.urlsplit(self.path);path=urllib.parse.unquote(parsed.path)
            if parsed.scheme or parsed.netloc or '\\' in path or '..' in Path(path).parts:
                return self.reply(400,{'error':'Invalid path'})
            if path=='/ccc/preview':
                if self.command!='GET' or not self.server.preview_relay:return self.reply(404,{'error':'Shared preview is disabled'})
                selected=self.server.config.get('sharedPreviewCameras')
                if selected is not None:
                    query=urllib.parse.parse_qs(parsed.query)
                    if not any(query.get('node')==[item['node']] and query.get('cameraId')==[item['cameraId']] for item in selected):
                        return self.reply(404,{'error':'Camera uses its existing direct preview'})
                return self.server.preview_relay.serve(self,parsed.query)
            if path=='/ccc/preview/status':
                return self.reply(200,self.server.preview_relay.status() if self.server.preview_relay else {'enabled':False,'sources':[]})
            if path=='/ccc/health':
                state=self.server.health.snapshot() if self.server.health else {}
                headers=[]
                if self.headers.get('Origin') in self.server.config['publicOrigins']:
                    headers=[('Access-Control-Allow-Origin',self.headers['Origin']),('Vary','Origin')]
                return self.reply(200,{'role':'coordinator-frontend','cameraHost':False,'origins':self.server.config['publicOrigins'],'preferredOrigin':state.get('coordinator',{}).get('preferredOrigin')},headers=headers)
            if path=='/ccc/system/health' and self.server.health:
                self.server.health.observe_client(self.client_address[0])
                return self.reply(200,self.server.health.snapshot())
            if path=='/ccc/cameras':
                # Descriptive hardware inventory is separate from active camera
                # APIs. Never forward this to Pi4 or manufacture live Controls.
                state=self.server.health.snapshot() if self.server.health else {}
                return self.reply(200,state.get('cameraInputs',{'version':1,'status':'starting' if self.server.config.get('cameraInventory') else 'disabled','cameras':[],'captureEnabled':False}))
            if path=='/ccc/agent-heartbeat' and self.server.health:
                state=self.server.health.heartbeat(self.client_address[0])
                return self.reply(200,state) if state else self.reply(403,{'error':'Enrolled camera required'})
            if path.startswith('/storage/'):
                return self.proxy(self.server.config['backendOrigin'],self.path[len('/storage'):])
            # Discovery must never mistake this gateway for another camera.
            if path in ('/cameras','/hub/capabilities'):
                return self.reply(404,{'error':'This computer hosts CCC; select a camera to open its controls.'})
            name=ALIASES.get(path,path.lstrip('/'))
            candidate=self.server.web/name
            if path in ('/','/recordings','/coral-queue','/library-workflows') and self.server.config.get('preferEthernet') and self.server.health and urllib.parse.parse_qs(parsed.query).get('ccc-fallback')!=['1']:
                state=self.server.health.snapshot();preferred=state.get('coordinator',{}).get('preferredOrigin')
                if preferred in self.server.config['publicOrigins'] and preferred!=self.request_origin():
                    return self.reply(307,b'',headers=[('Location',preferred+self.path)])
            if (Path(name).name==name and not candidate.is_symlink() and candidate.is_file()
                    and candidate.suffix in ('.html','.js','.css','.svg','.png','.ico','.json','.webmanifest')):
                body=candidate.read_bytes()
                if candidate.suffix=='.html' and path not in ('/ccc_preferences.html',):
                    if 'ccc-ui-migrated-v1=1' not in self.headers.get('Cookie',''):
                        return self.reply(200,self.migration_page(), 'text/html; charset=utf-8')
                    if name=='index.html':
                        bootstrap="""<script>window.CCCFrontendCameraFree=true;if(!new URLSearchParams(location.search).has('view')&&!new URLSearchParams(location.search).has('monitor-embed')){const u=new URL(location.href);u.searchParams.set('view','all');history.replaceState(null,'',u)};</script>"""
                        body=body.replace(b'<head>',b'<head>'+bootstrap.encode(),1)
                        if self.server.preview_relay:
                            selected=json.dumps(self.server.config.get('sharedPreviewCameras')).replace('<','\\u003c')
                            native=json.dumps(self.server.config.get('nativePreview') is True)
                            body=body.replace(b'<head>',('<head><script>window.CCCSharedPreview=true;window.CCCSharedPreviewCameras='+selected+';window.CCCNativePreview='+native+';</script>').encode(),1)
                        if self.server.config.get('overviewDetectedOnly'):
                            options=json.dumps(self.server.config.get('overviewAutoLiveOrigins',[])).replace('<','\\u003c')
                            body=body.replace(b'<head>',('<head><script>window.CCCOverviewDetectedOnly=true;window.CCCOverviewAutoLiveOrigins='+options+';</script>').encode(),1)
                        if self.server.health:
                            panel=self.server.config.get('coordinatorPanel',True)
                            options=json.dumps({'origins':self.server.config['publicOrigins'],'label':self.server.config.get('healthLabel','Coordinator'),'panel':panel}).replace('<','\\u003c')
                            assets=('<link rel="stylesheet" href="/coordinator_health.css">' if panel else '')+'<script>window.CCCCoordinator='+options+';</script><script defer src="/coordinator_health.js"></script>'
                            body=body.replace(b'</head>',assets.encode()+b'</head>',1)
                return self.reply(200,body,{'html':'text/html','js':'text/javascript','css':'text/css','svg':'image/svg+xml','png':'image/png','ico':'image/x-icon','webmanifest':'application/manifest+json','json':'application/json'}[candidate.suffix[1:]])
            return self.proxy(self.server.config['cameraOrigin'],self.path)
        except ValueError:return self.reply(400,{'error':'Unknown frontend address'})

    def do_HEAD(self):self.do_GET()
    def do_POST(self):
        if self.server.admin:return self.proxy(self.server.config['adminOrigin'],self.path)
        if urllib.parse.urlsplit(self.path).path in ('/ccc/preview','/ccc/preview/status'):
            return self.reply(405,{'error':'Preview routes are read-only'})
        if urllib.parse.urlsplit(self.path).path.startswith('/storage/'):
            return self.proxy(self.server.config['backendOrigin'],self.path[len('/storage'):])
        return self.proxy(self.server.config['cameraOrigin'],self.path)

    def migration_page(self):
        sources=list(dict.fromkeys(self.server.config.get('legacyOrigins',[])+self.server.config['publicOrigins']))
        config=json.dumps({'sources':sources},separators=(',',':')).replace('<','\\u003c')
        html='''<!doctype html><html><head><meta charset="utf-8"><title>Camera Command Center</title><meta name="viewport" content="width=device-width"><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#edf5f6;color:#18303a;font:16px system-ui}.card{padding:32px;max-width:480px;border:1px solid #bfd5db;border-radius:24px;background:#fff}b{color:#07836e}p{line-height:1.6;color:#58717c}button{background:#07836e;color:white;border:0;padding:12px 18px;border-radius:12px;font-weight:700;cursor:pointer}@media(prefers-color-scheme:dark){body{background:#071318;color:#e1eeef}.card{background:#10232b;border-color:#294952}p{color:#a9bdc5}}</style></head><body><section class="card"><b>CAMERA COMMAND CENTER</b><h1>Your new CCC home</h1><p>Bringing your saved camera layout, zoom and Library preferences across…</p><button id="continue">Open Command Center</button></section><script>const cfg=CONFIG;
const allowed=k=>/^(camera-overview-|camera-dvr-panel-open-v1:|ccc-media-zoom-v1$|ccc-library-|ccc-workflow-|tcameraTimestampVisible$|tcameraWebMuted$|tcameraAlertMuted$)/.test(k);
let finished=false;
function done(){if(finished)return;finished=true;document.cookie='ccc-ui-migrated-v1=1; Path=/; SameSite=Lax; Max-Age=31536000';const u=new URL(location.href);if(u.hash.startsWith('#ccc-migrate='))u.hash='';location.replace(u.href)}
document.getElementById('continue').onclick=done;
async function start(){
 if(location.hash.startsWith('#ccc-migrate=')){
  try{const raw=location.hash.slice(13);if(raw.length>1500000)throw Error('Preferences too large');const bytes=Uint8Array.from(atob(raw),c=>c.charCodeAt(0)),data=JSON.parse(new TextDecoder().decode(bytes));if(!cfg.sources.includes(data.sourceOrigin))throw Error('Unknown source');for(const[k,v]of Object.entries(data.values||{})){if(allowed(k)&&typeof v==='string'&&v.length<=262144&&localStorage.getItem(k)===null)localStorage.setItem(k,v)}}catch(_){}return done();
 }
 for(const source of cfg.sources){
  if(source===location.origin)continue;
  try{const r=await fetch(source+'/monitor/health',{credentials:'omit',signal:AbortSignal.timeout(1600)});if(!r.ok)continue;if(finished)return;finished=true;location.replace(source+'/ccc_preferences.html?return='+encodeURIComponent(location.href));return}catch(_){}
 }
 done();
}
start();setTimeout(done,5000);</script></body></html>'''
        return html.replace('CONFIG',config,1).encode()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--admin',action='store_true');args=parser.parse_args()
    config=validate(json.loads(CONFIG.read_text()))
    inherited=None
    if not args.admin and os.environ.get('LISTEN_PID')==str(os.getpid()) and os.environ.get('LISTEN_FDS')=='1':
        inherited=socket.fromfd(3,socket.AF_INET,socket.SOCK_STREAM)
        if inherited.getsockname()[1]!=80:raise ValueError('Unexpected frontend listener')
    server=Server(('0.0.0.0',8443 if args.admin else 80),config,admin=args.admin,inherited_socket=inherited)
    if args.admin:
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.minimum_version=ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(config['tlsCert'],config['tlsKey']);server.socket=context.wrap_socket(server.socket,server_side=True)
    server.serve_forever()


if __name__=='__main__':main()
