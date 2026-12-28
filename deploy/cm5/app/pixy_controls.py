"""Same-origin browser adapter; the private servo credential stays on the Pi."""
import ipaddress,json,math,re,subprocess,time,uuid,threading,urllib.request,urllib.parse,urllib.error,os,shutil,tempfile
from pathlib import Path
import camera_framing
import camera_catalog
SETTINGS=Path('/var/lib/tcamera-hub/manual-controls.json')
VIEWS=Path('/var/lib/tcamera-hub/pixy-saved-views.json')
CENTER=Path('/var/lib/tcamera-hub/pixy-center.json')
LOCK=threading.Lock()
PAN_CENTER_LOCK=threading.Lock()
PAN_CENTER=None
_HOST_CACHE_LOCK=threading.Lock()
_HOST_CACHE=(0.0,frozenset())
PAN_MIN=0
PAN_MAX=1000
PAN_RANGE_VERSION=5
DEFAULT={'pan_min':PAN_MIN,'pan_max':PAN_MAX,'tilt_min':250,'tilt_max':750,'step':10,'pan_direction':-1,'tilt_direction':1}
DEFAULT.update(camera_framing.video_settings({}))
VIDEO_MODES=camera_framing.VIDEO_MODES
MAX_SAVED_VIEWS=32
COMMAND_LOCK_WAIT=.35
BUSY_RETRY_WINDOW=.8
BUSY_RETRY_DELAY=.04
# Allow the USB service's .35s lock wait + .65s response deadline, with margin.
COMMAND_ATTEMPT_RESERVE=1.05

class ControllerBusyError(Exception):
 def __init__(self,message='Camera controls are busy; command not executed'):
  super().__init__(message)
  self.response={'error':str(message)[:160],'code':'controller_busy','executed':False,'retryable':True}

def _local_http_hosts():
 """Return this device's HTTP hostnames/IPs, refreshed at most once a minute."""
 global _HOST_CACHE
 now=time.monotonic()
 with _HOST_CACHE_LOCK:
  if now-_HOST_CACHE[0]<60 and _HOST_CACHE[1]:return _HOST_CACHE[1]
  hosts={'localhost','127.0.0.1','::1'}
  try:
   name=Path('/etc/hostname').read_text().strip().lower().rstrip('.')
   if name:
    hosts.add(name);hosts.add(name+'.local')
  except OSError:pass
  try:
   result=subprocess.run(['hostname','-I'],capture_output=True,text=True,timeout=1,check=True)
   for item in result.stdout.split():
    address=item.split('%',1)[0]
    try:
     parsed=ipaddress.ip_address(address)
     if not parsed.is_unspecified and not parsed.is_multicast:hosts.add(address.lower())
    except ValueError:continue
  except (OSError,subprocess.SubprocessError):pass
  _HOST_CACHE=(now,frozenset(hosts))
  return _HOST_CACHE[1]

def _same_origin_json_request(headers):
 """Allow JSON control posts only when the Origin is this host's own origin."""
 raw_host=headers.get('Host','').strip()
 origin=headers.get('Origin','').strip()
 if headers.get_content_type()!='application/json' or not raw_host or not origin:return False
 try:
  host=urllib.parse.urlsplit('//'+raw_host)
  source=urllib.parse.urlsplit(origin)
  host_name=(host.hostname or '').lower().rstrip('.')
  source_name=(source.hostname or '').lower().rstrip('.')
  host_port=host.port
  source_port=source.port
 except ValueError:return False
 if (source.scheme!='http' or source.path or source.query or source.fragment or
     source.username or source.password or host.username or host.password or
     host_name!=source_name or host_port not in (None,80) or source_port not in (None,80)):
  return False
 return host_name in _local_http_hosts()

def settings():
 try:raw=json.loads(SETTINGS.read_text())
 except (OSError,ValueError):raw={}
 if raw.get('pan_range_version')!=PAN_RANGE_VERSION:
  migrated=dict(raw)
  migrated['pan_min']=PAN_MIN;migrated['pan_max']=PAN_MAX
  for key in ('startup_enabled','startup_pan','startup_pan_opposite','startup_pan_opposite_target','startup_tilt'):
   migrated.pop(key,None)
  migrated['pan_range_version']=PAN_RANGE_VERSION
  try:
   backup=SETTINGS.with_suffix('.json.pre-pan-range-v5')
   if SETTINGS.exists() and not backup.exists():shutil.copy2(SETTINGS,backup)
   SETTINGS.parent.mkdir(parents=True,exist_ok=True)
   temp=SETTINGS.with_suffix('.tmp');temp.write_text(json.dumps(migrated));os.chmod(temp,0o600);temp.replace(SETTINGS)
   raw=migrated
  except OSError:pass
 raw.pop('pan_range_version',None)
 for key in ('startup_enabled','startup_pan','startup_pan_opposite','startup_pan_opposite_target','startup_tilt'):
  raw.pop(key,None)
 return dict(DEFAULT,**dict(raw,**camera_framing.video_settings(raw, camera_catalog.choose())))
def saved_center(s=None):
 """Read the durable, non-secret center shared with the servo startup service."""
 try:
  with CENTER.open('r',encoding='utf-8') as source:text=source.read(2049)
  if len(text)>2048:return None
  raw=json.loads(text)
 except (OSError,ValueError,TypeError):return None
 if not isinstance(raw,dict) or set(raw)!={'version','pan','tilt'} or type(raw.get('version')) is not int or raw['version']!=1:return None
 pan,tilt=raw.get('pan'),raw.get('tilt')
 if type(pan) is not int or type(tilt) is not int or not PAN_MIN<=pan<=PAN_MAX or not 250<=tilt<=750:return None
 s=settings() if s is None else s
 if not s['pan_min']<=pan<=s['pan_max'] or not s['tilt_min']<=tilt<=s['tilt_max']:return None
 return {'pan':pan,'tilt':tilt}

def save_center(pan,tilt,s):
 if type(pan) is not int or type(tilt) is not int:raise ValueError('Current pan and tilt must be integers')
 if not (PAN_MIN<=pan<=PAN_MAX and 250<=tilt<=750 and s['pan_min']<=pan<=s['pan_max'] and s['tilt_min']<=tilt<=s['tilt_max']):
  raise ValueError('Current position is outside the configured movement limits')
 CENTER.parent.mkdir(parents=True,exist_ok=True)
 fd,name=tempfile.mkstemp(prefix='.pixy-center-',suffix='.tmp',dir=CENTER.parent)
 temp=Path(name)
 try:
  with os.fdopen(fd,'w',encoding='utf-8') as output:
   json.dump({'version':1,'pan':pan,'tilt':tilt},output,separators=(',',':'));output.write('\n');output.flush();os.fsync(output.fileno())
  # Only calibration coordinates: the unprivileged servo service needs read access.
  temp.chmod(0o644);temp.replace(CENTER)
  if os.name!='nt':
   directory=os.open(CENTER.parent,os.O_RDONLY|os.O_DIRECTORY)
   try:os.fsync(directory)
   finally:os.close(directory)
 finally:
  try:temp.unlink()
  except FileNotFoundError:pass

def pan_center():
 saved=saved_center()
 if saved is not None:return saved['pan']
 with PAN_CENTER_LOCK:return PAN_CENTER
def set_pan_center(value):
 global PAN_CENTER
 with PAN_CENTER_LOCK:PAN_CENTER=value
def tilt_center(s=None):
 """Use the saved vertical center, or the safe midpoint until one is saved."""
 s=settings() if s is None else s
 saved=saved_center(s)
 if saved is not None:return saved['tilt']
 return (s['tilt_min']+s['tilt_max'])//2

def center_state(s=None):
 s=settings() if s is None else s
 saved=saved_center(s)
 if saved is not None:return {'panCenter':saved['pan'],'tiltCenter':saved['tilt'],'centerSaved':True}
 return {'panCenter':pan_center(),'tiltCenter':(s['tilt_min']+s['tilt_max'])//2,'centerSaved':False}
def positions():
 try:raw=json.loads(VIEWS.read_text())
 except (OSError,ValueError,TypeError):return []
 if not isinstance(raw,list):return []
 result=[]
 for item in raw[:MAX_SAVED_VIEWS]:
  if not isinstance(item,dict):continue
  view_id=item.get('id');name=item.get('name');pan=item.get('pan');tilt=item.get('tilt')
  if (not isinstance(view_id,str) or not re.fullmatch(r'[a-f0-9]{32}',view_id)
      or not isinstance(name,str) or not name.strip() or len(name)>48
      or type(pan) is not int or type(tilt) is not int
      or not PAN_MIN<=pan<=PAN_MAX or not 250<=tilt<=750):continue
  result.append({'id':view_id,'name':name,'pan':pan,'tilt':tilt})
 return result
def save_positions(items):
 VIEWS.parent.mkdir(parents=True,exist_ok=True)
 temp=VIEWS.with_suffix('.tmp');temp.write_text(json.dumps(items,separators=(',',':'))+'\n')
 temp.chmod(0o600);temp.replace(VIEWS)
def valid_position(body,s):
 name=body.get('name');pan=body.get('pan');tilt=body.get('tilt')
 if not isinstance(name,str) or not name.strip() or len(name.strip())>48:raise ValueError('View name must be 1–48 characters')
 if type(pan) is not int or type(tilt) is not int:raise ValueError('Integer pan and tilt positions are required')
 if not s['pan_min']<=pan<=s['pan_max'] or not s['tilt_min']<=tilt<=s['tilt_max']:raise ValueError('View is outside this camera’s safe movement limits')
 return {'id':uuid.uuid4().hex,'name':name.strip(),'pan':pan,'tilt':tilt}
def call(path,body=None,timeout=2):
 token=json.loads(Path('/etc/pixy-servo/config.json').read_text())['token']
 if body is not None:body=dict(body,command_id=str(uuid.uuid4()),issued_at_ms=int(time.time()*1000))
 req=urllib.request.Request('http://127.0.0.1:8085'+path,data=None if body is None else json.dumps(body).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
 started=time.monotonic();deadline=started+timeout;attempts=0
 while True:
  attempts+=1
  try:
   with urllib.request.urlopen(req,timeout=max(.001,deadline-time.monotonic())) as r:return json.load(r)
  except urllib.error.HTTPError as error:
   # Only this explicit pre-write rejection proves that no servo command ran.
   # Duplicate/expired IDs, USB timeouts and lost responses must never retry.
   if error.code!=409:raise
   try:details=json.loads(error.read(4096))
   except (ValueError,OSError,TypeError):raise error
   if not (isinstance(details,dict) and details.get('code')=='controller_busy' and
           details.get('executed') is False and details.get('retryable') is True):raise
   error.close()
   busy=ControllerBusyError(details.get('error') or 'Camera controls are busy; command not executed')
   now=time.monotonic()
   if (body is None or path not in ('/move','/led') or attempts>=3 or
       now-started>=BUSY_RETRY_WINDOW or deadline-now<COMMAND_ATTEMPT_RESERVE+BUSY_RETRY_DELAY):raise busy
   # Reuse the complete request, including UUID and original timestamp. The
   # USB service releases freshness reservations only for this pre-write busy.
   time.sleep(BUSY_RETRY_DELAY)
def capture_startup_pan_center():
 """Sample a fallback only until the user saves a persistent two-axis center."""
 if saved_center() is not None:return
 while True:
  try:
   current=call('/state',timeout=2)
   if current.get('connected'):
    if pan_center() is None:set_pan_center(current['pan'])
    return
  except Exception:
   pass
  time.sleep(2)

threading.Thread(target=capture_startup_pan_center,name='pixy-startup-pan-center',daemon=True).start()
def preview_jpeg():
 try:
  token=json.loads(Path('/etc/pixy-servo/config.json').read_text())['token']
  req=urllib.request.Request('http://127.0.0.1:8085/frame.jpg',headers={'Authorization':'Bearer '+token})
  with urllib.request.urlopen(req,timeout=4) as response:
   if response.headers.get_content_type()!='image/jpeg':raise ValueError('Pixy preview is not a JPEG')
   data=response.read(2*1024*1024+1)
 except Exception:
  # During physical positioning, the release helper owns Pixy USB and keeps
  # pan PWM disabled. It atomically publishes the same 316x208 Bayer frame so
  # the Pixy card remains a real Pixy preview instead of falling back to CSI.
  frame=Path('/run/tcamera-pixy-preview.raw')
  if not frame.is_file() or frame.stat().st_size!=316*208 or time.time()-frame.stat().st_mtime>3:
   raise ValueError('Pixy preview is unavailable')
  result=subprocess.run(['/usr/bin/ffmpeg','-hide_banner','-loglevel','error','-threads','1',
   '-f','rawvideo','-pixel_format','bayer_bggr8','-video_size','316x208','-i',str(frame),
   '-frames:v','1','-an','-c:v','mjpeg','-q:v','4','-f','image2pipe','pipe:1'],
   stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=3,check=True)
  data=result.stdout
 if len(data)>2*1024*1024 or len(data)<100 or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
  raise ValueError('Pixy preview JPEG is invalid or too large')
 return data
def _camera_motion_capability(camera_id,servo_connected,catalog=None):
 """Advertise PTZ only for the active ribbon source and its attached Pixy view.

 The browser never infers support from a host name or sensor model. A host
 with a live controller reports the capability for its selected CSI source;
 when a Pixy preview is attached to that same mount, it reports the same
 capability for the Pixy preview. Other inputs (including USB capture devices)
 remain ordinary, non-moving cameras.
 """
 try:
  inventory=catalog if isinstance(catalog,dict) else camera_catalog.selection(force=False)
  selected=inventory.get('selected') or {}
  selected_id=str(selected.get('id') or '')
  target=next((item for item in inventory.get('cameras',[]) if item.get('id')==camera_id and item.get('connected') is True),None)
  if servo_connected is not True or not target or not selected_id:return False
  if camera_id==selected_id:return target.get('backend')=='libcamera'
  return target.get('backend')=='pixy' and bool(target.get('previewOnly')) and selected.get('backend')=='libcamera'
 except Exception:
  return False
def _camera_motion_capabilities(servo_connected,catalog=None):
 try:
  inventory=catalog if isinstance(catalog,dict) else camera_catalog.selection(force=False)
  return {str(item.get('id')):{'panTilt':_camera_motion_capability(str(item.get('id')),servo_connected,inventory)}
          for item in inventory.get('cameras',[]) if isinstance(item,dict) and item.get('id')}
 except Exception:
  return {}
def _movement_response(camera_id,result):
 state=dict(result) if isinstance(result,dict) else {}
 state['cameraId']=camera_id;state['connected']=True
 state['capabilities']={'panTilt':True}
 state['settings']=settings();state.update(center_state(state['settings']));state['positions']=positions()
 return state
def handle(h,post=False):
 path=urllib.parse.urlsplit(h.path).path
 if path not in ('/controls/state','/controls/command','/controls/capabilities'):return False
 def reply(code,value):h.send_bytes(code,'application/json',json.dumps(value).encode())
 try:
  if not post and path=='/controls/capabilities':
    state=call('/state');inventory=camera_catalog.selection(force=False);connected=state.get('connected') is True
    reply(200,{'controllerConnected':connected,'cameraCapabilities':_camera_motion_capabilities(connected,inventory)});return True
  if not post and path=='/controls/state':
    query=urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query)
    inventory=camera_catalog.selection(force=False);selected=inventory.get('selected') or {}
    camera_id=(query.get('cameraId') or [selected.get('id','')])[0]
    s=call('/state')
    if s.get('connected') is True and type(s.get('pan')) is int and pan_center() is None:set_pan_center(s['pan'])
    s['cameraId']=camera_id;s['capabilities']={'panTilt':_camera_motion_capability(camera_id,s.get('connected') is True,inventory)}
    s['settings']=settings();s.update(center_state(s['settings']));s['videoModes']=camera_framing.video_modes(selected);s['positions']=positions();reply(200,s);return True
  if not post or path!='/controls/command':reply(405,{'error':'Method not allowed'});return True
  if not _same_origin_json_request(h.headers):
   reply(403,{'error':'Same-origin JSON required'});return True
  size=int(h.headers.get('Content-Length','0'))
  if not 0<size<=2048 or h.headers.get('Transfer-Encoding'):raise ValueError('Invalid request size')
  body=json.loads(h.rfile.read(size));action=body.get('action')
  if not LOCK.acquire(timeout=COMMAND_LOCK_WAIT):reply(409,ControllerBusyError().response);return True
  try:
   s=settings()
   inventory=None;selected_camera_id=''
   if action in ('move','go_pan_center','go_position','set_center','set_pan_center'):
    inventory=camera_catalog.selection(force=False);selected=inventory.get('selected') or {}
    selected_camera_id=str(body.get('cameraId') or selected.get('id') or '')
    if not _camera_motion_capability(selected_camera_id,True,inventory):raise ValueError('Movement is not available for this camera')
   if action=='settings':
    selected=camera_catalog.choose()
    updated={k:body.get(k,v) for k,v in s.items()}
    updated=camera_framing.select_target(s,updated,body,selected)
    if any(type(v) is not int for k,v in updated.items() if k!='preview_fps'):raise ValueError('Movement and image settings must be integers')
    if type(updated['preview_fps']) not in (int,float) or not math.isfinite(updated['preview_fps']):raise ValueError('FPS must be a finite number')
    if not (PAN_MIN<=updated['pan_min']<updated['pan_max']<=PAN_MAX and 250<=updated['tilt_min']<updated['tilt_max']<=750 and 1<=updated['step']<=65535 and updated['pan_direction'] in (-1,1) and updated['tilt_direction'] in (-1,1)):raise ValueError('Pan limits must be within 0–1000; tilt and movement settings must also be valid')
    mode=next((m for m in camera_framing.video_modes(selected) if (m['width'],m['height'])==(updated['width'],updated['height'])),None)
    if not (mode and 1<=updated['preview_fps']<=mode['maxFps'] and 70<=updated['jpeg_quality']<=95 and updated['sharpening'] in (0,1)):raise ValueError('Invalid video settings or FPS above this resolution limit')
    saved=saved_center(s)
    if saved is not None and not (updated['pan_min']<=saved['pan']<=updated['pan_max'] and updated['tilt_min']<=saved['tilt']<=updated['tilt_max']):
     raise ValueError('These limits exclude the saved center; set a new center inside them first')
    persisted=dict(updated,pan_range_version=PAN_RANGE_VERSION);temp=SETTINGS.with_suffix('.tmp');temp.write_text(json.dumps(persisted));os.chmod(temp,0o600);temp.replace(SETTINGS)
    reply(200,dict(ok=True,settingsSaved=True,**center_state(updated)));return True
   if action=='move':
    pan,tilt=body.get('pan'),body.get('tilt')
    if type(pan) is not int or type(tilt) is not int:raise ValueError('Integer pan and tilt required')
    if not s['pan_min']<=pan<=s['pan_max']:raise ValueError(f'Pan must be within the configured {s["pan_min"]}–{s["pan_max"]} range (Pixy supports 0–1000)')
    result=call('/move',{'pan':pan,'tilt':max(s['tilt_min'],min(s['tilt_max'],tilt))})
    state=_movement_response(selected_camera_id,result);state.update(pan=pan,tilt=max(s['tilt_min'],min(s['tilt_max'],tilt)))
    reply(200,state);return True
   if action in ('set_center','set_pan_center'):
    live=call('/state',timeout=2)
    if live.get('connected') is not True:raise ValueError('Pixy is not connected')
    save_center(live.get('pan'),live.get('tilt'),s)
    set_pan_center(live['pan'])
    reply(200,dict(ok=True,**center_state(s)));return True
   if action=='go_pan_center':
    # Keep the legacy action name for cached clients; Center now centers both axes.
    center=pan_center()
    if center is None:
     live=call('/state',timeout=2)
     if live.get('connected') is True and type(live.get('pan')) is int:set_pan_center(live['pan']);center=live['pan']
    if center is None:raise ValueError('Pan center is not available yet')
    # Never preserve a stale tilt supplied by a browser or an in-flight nudge.
    tilt=tilt_center(s)
    center=max(s['pan_min'],min(s['pan_max'],center))
    result=call('/move',{'pan':center,'tilt':tilt})
    state=_movement_response(selected_camera_id,result);state.update(pan=center,tilt=tilt)
    reply(200,state);return True
   if action=='save_position':
    view=valid_position(body,s);items=positions()
    if len(items)>=MAX_SAVED_VIEWS:raise ValueError(f'You can save up to {MAX_SAVED_VIEWS} views')
    items.append(view);save_positions(items);reply(200,{'ok':True,'positions':items});return True
   if action=='delete_position':
    view_id=body.get('id')
    if not isinstance(view_id,str) or not re.fullmatch(r'[a-f0-9]{32}',view_id):raise ValueError('Invalid saved view')
    items=positions();updated=[item for item in items if item['id']!=view_id]
    if len(updated)==len(items):raise ValueError('Saved view no longer exists')
    save_positions(updated);reply(200,{'ok':True,'positions':updated});return True
   if action=='go_position':
    view_id=body.get('id')
    if not isinstance(view_id,str) or not re.fullmatch(r'[a-f0-9]{32}',view_id):raise ValueError('Invalid saved view')
    view=next((item for item in positions() if item['id']==view_id),None)
    if view is None:raise ValueError('Saved view no longer exists')
    if not s['pan_min']<=view['pan']<=s['pan_max']:raise ValueError('Saved view is outside the configured pan range')
    if not s['tilt_min']<=view['tilt']<=s['tilt_max']:raise ValueError('Saved view is outside the configured tilt range')
    result=call('/move',{'pan':view['pan'],'tilt':view['tilt']})
    state=_movement_response(selected_camera_id,result);state.update(pan=view['pan'],tilt=view['tilt'])
    reply(200,state);return True
   if action=='led':
    rgb={c:body.get(c) for c in ('r','g','b')}
    if any(type(v) is not int or not 0<=v<=255 for v in rgb.values()):raise ValueError('Invalid LED color')
    reply(200,call('/led',rgb));return True
   raise ValueError('Unknown action; tracking remains disabled')
  finally:LOCK.release()
 except ControllerBusyError as error:reply(409,error.response)
 except ValueError as e:reply(400,{'error':str(e)})
 except Exception as error:reply(503,{'error':'Camera controller unavailable: '+str(error)[:160]+'; command not retried'})
 return True
