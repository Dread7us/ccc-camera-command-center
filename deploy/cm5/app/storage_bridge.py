"""Camera library: local-first storage, verified external mirror, bounded exports.

Runs separately from capture so disk/network trouble cannot stop the camera.
Never moves or deletes source captures. Only finalized files are exported.
"""
import argparse,contextlib,hashlib,json,os,re,shutil,sqlite3,stat,subprocess,threading,time,urllib.parse,urllib.request,uuid
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

BASE=Path('/var/lib/camera-storage');CONFIG=Path('/etc/camera-storage.json')
LOCK=threading.RLock();FILES={};STATE={'mode':'starting','message':'Indexing local captures','sources':{}};CFG={};CURSORS={}
RECORDING_LOCK=threading.RLock();RECORDING_POLICY={};RECORDING_STATE={}
RECORDING_POLICY_FILE=BASE/'recording-policy.json'
MAX_FILE=8*1024**3
LOCAL_RECORDER=None
def digest(path):
 h=hashlib.sha256()
 with path.open('rb') as f:
  for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
 return h.hexdigest()
def roots():return {'photos':Path(CFG['photos']), 'videos':Path(CFG['videos'])}
def safe_source(kind,name):
 if kind not in roots() or not re.fullmatch(r'[A-Za-z0-9_.-]{1,180}',name) or '..' in name:return None
 root=roots()[kind];p=root/name
 if p.is_symlink() or p.parent.resolve()!=root.resolve():return None
 return p
def scan():
 items={}
 for kind,root in roots().items():
  if not root.exists():continue
  for p in root.iterdir():
   if p.is_symlink() or not p.is_file():continue
   name=p.name
   if kind=='photos' and (not re.fullmatch(r'(?:history|event)-[0-9-]+(?:\.companion|\.analysis|\.companion.analysis)?\.(?:jpg|json)',name)):continue
   if kind=='videos' and not name.endswith(('.mp4','.mkv','.webm','.avi','.json')):continue
   s=p.stat()
   if not 0<s.st_size<=MAX_FILE or time.time()-s.st_mtime<5:continue
   # A new photo is discoverable only after its final original JPEG exists.
   if kind=='photos':
    stem=re.match(r'((?:history|event)-[0-9-]+)',name).group(1)
    if not (root/(stem+'.jpg')).is_file():continue
   key=hashlib.sha256((kind+'/'+name+'/'+str(s.st_mtime_ns)).encode()).hexdigest()
   item={'id':key,'name':name,'kind':kind,'bytes':s.st_size,'mtime':s.st_mtime_ns,'epoch':s.st_mtime}
   match=re.fullmatch(r'(?:motion|manual|dvr)-([a-z0-9_-]{1,40})-\d{8}-\d{6}-([a-f0-9]{32})\.(mkv|json)',name) if kind=='videos' else None
   if match and LOCAL_RECORDER:
    try:
     job=LOCAL_RECORDER.status(match.group(2))
     if job.get('state')!='complete':continue
     item.update(camera=match.group(1),bufferJob=match.group(2))
    except (OSError,ValueError):continue
   items[key]=item
 with LOCK:FILES.clear();FILES.update(items)
 return items
def manifest(cursor='',limit=150,recent=False):
 with LOCK:items=[dict(v) for k,v in sorted(FILES.items()) if k>cursor]
 if recent:items.sort(key=lambda x:x['epoch'],reverse=True)
 batch=items[:24 if recent else limit]
 return {'camera':CFG['camera'],'items':batch,'next':batch[-1]['id'] if len(items)>limit else None,'total':len(FILES)}

@contextlib.contextmanager
def external():
 mount=Path(CFG['mount']);dev=Path('/dev/disk/by-uuid')/CFG['uuid'];descriptor=None;child=None
 try:
  if mount.resolve()!=mount or not mount.is_mount():raise OSError('IODD is not mounted')
  expected=dev.stat()
  if not stat.S_ISBLK(expected.st_mode) or mount.stat().st_dev!=expected.st_rdev:raise OSError('Different drive mounted; local storage retained')
  if mount.stat().st_dev==Path('/').stat().st_dev:raise OSError('Refusing external writes onto SD mountpoint')
  descriptor=os.open(mount,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
  if os.fstat(descriptor).st_dev!=expected.st_rdev:raise OSError('Drive changed during mount check')
  if os.fstatvfs(descriptor).f_flag & os.ST_RDONLY:raise OSError('IODD is read-only; retaining local copies')
  try:os.mkdir('camera-library',0o750,dir_fd=descriptor)
  except FileExistsError:pass
  child=os.open('camera-library',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor)
  root=Path('/proc/self/fd')/str(child)
  owner=root/'owner.json'
  if owner.is_symlink():raise OSError('Unsafe library marker')
  if not owner.exists():
   if any(root.iterdir()):raise OSError('Foreign library folder; refusing to overwrite')
   with owner.open('x') as f:json.dump({'application':'camera-library','version':1},f);f.flush();os.fsync(f.fileno())
  if json.loads(owner.read_text())!={'application':'camera-library','version':1}:raise OSError('Unrecognized library folder')
  if os.statvfs(root).f_bavail*os.statvfs(root).f_frsize < CFG.get('reserveBytes',2*1024**3):raise OSError('IODD reserve reached; retaining local copies')
  yield root
 finally:
  if child is not None:os.close(child)
  if descriptor is not None:os.close(descriptor)
@contextlib.contextmanager
def database():
 db=sqlite3.connect(BASE/'catalog.sqlite',timeout=10);db.row_factory=sqlite3.Row
 db.execute('PRAGMA journal_mode=WAL');db.execute('PRAGMA synchronous=FULL')
 db.execute('CREATE TABLE IF NOT EXISTS files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))')
 try:
  yield db
  db.commit()
 except BaseException:
  db.rollback();raise
 finally:db.close()
def request_json(url):
 with urllib.request.urlopen(url,timeout=8) as r:return json.loads(r.read(5*1024*1024))
def ensure_dirs(root,parts):
 p=root
 for part in parts:
  p=p/part
  if p.is_symlink():raise OSError('Unsafe library directory')
  p.mkdir(exist_ok=True)
 return p
def copy_item(db,camera,item,remote=None):
 if not re.fullmatch('[a-z0-9_-]{1,40}',camera) or not re.fullmatch('[a-f0-9]{64}',item['id']):raise ValueError('Invalid camera/item')
 if item['kind'] not in ('photos','videos') or not re.fullmatch(r'[A-Za-z0-9_.-]{1,180}',item['name']) or '..' in item['name']:raise ValueError('Unsafe name')
 if not 0<int(item['bytes'])<=MAX_FILE:raise ValueError('Unsafe size')
 old=db.execute('SELECT * FROM files WHERE camera=? AND id=?',(camera,item['id'])).fetchone()
 with external() as root:
  date=datetime.fromtimestamp(item['epoch'],timezone.utc).strftime('%Y-%m-%d')
  folder=ensure_dirs(root,[camera,item['kind'],date]);versioned=item['id'][:16]+'-'+item['name'];dest=folder/versioned;rel=f"{camera}/{item['kind']}/{date}/{versioned}"
  if dest.is_symlink():raise OSError('Unsafe target')
  if old and old['mtime']==item['mtime'] and old['bytes']==item['bytes'] and old['path']==rel and dest.is_file() and dest.stat().st_size==item['bytes']:return False
  if shutil.disk_usage(root).free < CFG.get('reserveBytes',2*1024**3)+item['bytes']:raise OSError('IODD free-space reserve reached')
  temp=folder/('.'+item['id']+'.'+uuid.uuid4().hex+'.partial')
  try:
   if remote:
    source=urllib.request.urlopen(remote+'/storage/export?id='+item['id'],timeout=15)
    expected=source.headers.get('X-Content-SHA256','')
   else:
    path=safe_source(item['kind'],item['name']);expected=digest(path);source=path.open('rb')
   if not re.fullmatch('[a-f0-9]{64}',expected):source.close();raise OSError('Source verification missing')
   h=hashlib.sha256();size=0
   with source,temp.open('xb') as out:
    while True:
     block=source.read(256*1024)
     if not block:break
     size+=len(block)
     if size>item['bytes']:raise OSError('Source changed during transfer')
     out.write(block);h.update(block)
    out.flush();os.fsync(out.fileno())
   if size!=item['bytes'] or h.hexdigest()!=expected:raise OSError('Transfer verification failed; local original retained')
   if digest(temp)!=expected:raise OSError('Disk readback failed')
   os.replace(temp,dest)
   if os.name!='nt':
    fd=os.open(folder,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)
   db.execute('INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?)',(camera,item['id'],item['name'],item['kind'],size,item['mtime'],item['epoch'],rel,expected));db.commit()
   return True
  finally:temp.unlink(missing_ok=True)
def sync_source(db,camera,url=None):
 copied=0;cursor=CURSORS.get(camera,'');seen=0
 recent=request_json(url+'/storage/manifest?recent=1') if url else manifest(recent=True)
 if recent.get('camera')!=camera:raise OSError('Camera identity mismatch')
 for item in recent['items']:copied+=bool(copy_item(db,camera,item,url))
 for _ in range(1):
  page=request_json(url+'/storage/manifest?cursor='+cursor) if url else manifest(cursor)
  if page.get('camera')!=camera:raise OSError('Camera identity mismatch')
  with LOCK:STATE['sources'][camera]={'state':'syncing','indexed':page['total'],'checked':seen,'copiedThisPass':copied}
  for item in page['items']:
   copied+=bool(copy_item(db,camera,item,url));seen+=1
   with LOCK:STATE['sources'][camera].update(checked=seen,copiedThisPass=copied)
   time.sleep(.01)
  cursor=page.get('next');CURSORS[camera]=cursor or ''
 with LOCK:STATE['sources'][camera].update(state='backfilling' if cursor else 'pass-complete',lastSuccess=time.time())
def worker():
 while True:
  try:
   scan()
   if CFG.get('central'):
    with external():pass
    with LOCK:STATE.update(mode='external',message='IODD available; local originals retained for fallback',path='/srv/camera-dvr/camera-library')
    def sync_one(camera,url):
     try:
      with database() as db:sync_source(db,camera,url)
     except Exception as e:
      with LOCK:STATE['sources'][camera]={'state':'retrying','message':str(e)[:200],'localOriginalsRetained':True}
    tasks=[]
    for camera,url in [(CFG['camera'],None),*[(s['camera'],s['url']) for s in CFG.get('sources',[])]]:
     t=threading.Thread(target=sync_one,args=(camera,url),daemon=True);t.start();tasks.append(t)
    for t in tasks:t.join()
   else:
    with LOCK:STATE.update(mode='local',message='Captures remain on this Pi; central archive pulls verified copies')
  except Exception as e:
   with LOCK:STATE.update(mode='local-fallback',message=str(e)[:200]+'; local captures continue')
  time.sleep(15)
def scan_loop():
 while True:
  try:scan()
  except Exception:pass
  time.sleep(30)
def recorder_catalog():
 return {item['camera']:item for item in CFG.get('recorders',[]) if isinstance(item,dict) and re.fullmatch(r'[a-z0-9-]{1,24}',str(item.get('camera',''))) and isinstance(item.get('stillUrl'),str)}
def load_recording_policy():
 global RECORDING_POLICY
 catalog=recorder_catalog();loaded={}
 try:
  source=json.loads(RECORDING_POLICY_FILE.read_text())
  if isinstance(source,dict):loaded=source
 except (OSError,ValueError,TypeError):pass
 with RECORDING_LOCK:
  RECORDING_POLICY={camera:{'video':bool(loaded.get(camera,{}).get('video',False)),'stills':bool(loaded.get(camera,{}).get('stills',False))} for camera in catalog}
  for camera,item in catalog.items():RECORDING_STATE[camera]={'camera':camera,'label':item.get('label',camera),'video':RECORDING_POLICY[camera]['video'],'stills':RECORDING_POLICY[camera]['stills'],'videoState':'starting' if RECORDING_POLICY[camera]['video'] else 'off','stillState':'starting' if RECORDING_POLICY[camera]['stills'] else 'off','lastStillEpoch':None,'lastVideoEpoch':None,'error':''}
def save_recording_policy():
 temp=RECORDING_POLICY_FILE.with_suffix('.tmp')
 with RECORDING_LOCK:payload=json.dumps(RECORDING_POLICY,separators=(',',':'))+'\n'
 temp.write_text(payload);os.chmod(temp,0o640);os.replace(temp,RECORDING_POLICY_FILE)
def recording_status():
 with RECORDING_LOCK:
  cameras=[dict(RECORDING_STATE[camera]) for camera in recorder_catalog() if camera in RECORDING_STATE]
 return {'cameras':cameras,'videoSegmentMinutes':5,'stillIntervalSeconds':30,'storage':'DVR archive','note':'Video is stored in five-minute segments. Stills are saved every 30 seconds. Local originals remain available if the external drive disconnects.'}
def set_recording(camera,kind,enabled):
 if camera not in recorder_catalog() or kind not in ('video','stills') or not isinstance(enabled,bool):raise ValueError('Invalid recording request')
 with RECORDING_LOCK:
  RECORDING_POLICY[camera][kind]=enabled;RECORDING_STATE[camera][kind]=enabled
  RECORDING_STATE[camera]['videoState' if kind=='video' else 'stillState']='starting' if enabled else 'stopping'
  RECORDING_STATE[camera]['error']=''
 save_recording_policy();return recording_status()
def fetch_jpeg(url):
 request=urllib.request.Request(url,headers={'User-Agent':'T-Camera-DVR/1'})
 with urllib.request.urlopen(request,timeout=8) as response:
  if response.headers.get_content_type()!='image/jpeg':raise OSError('Camera did not return JPEG')
  body=response.read(16*1024*1024+1)
 if not 1024<=len(body)<=16*1024*1024 or body[:2]!=b'\xff\xd8' or body[-2:]!=b'\xff\xd9':raise OSError('Camera frame was incomplete')
 return body
def still_name(camera):
 now=datetime.now(timezone.utc);suffix={'pi3':'3','pi4':'4','cm5':'5'}.get(camera,'0')
 return 'history-'+now.strftime('%Y%m%d-%H%M%S-')+f'{now.microsecond//1000:03d}-{suffix}'
def write_periodic_still(camera,item,body):
 root=Path(CFG['photos']);root.mkdir(parents=True,exist_ok=True);stem=still_name(camera);image=root/(stem+'.jpg');meta=root/(stem+'.json');tmp=image.with_suffix('.jpg.partial')
 tmp.write_bytes(body);os.replace(tmp,image);stamp=time.time();os.utime(image,(stamp,stamp))
 payload={'source':'dvr-periodic-still','cameraId':camera,'cameraLabel':item.get('label',camera),'epoch':stamp,'jpegBytes':len(body),'trigger':'scheduled-dvr-still','storageKey':stem}
 temp=meta.with_suffix('.json.partial');temp.write_text(json.dumps(payload,separators=(',',':')));os.replace(temp,meta);os.utime(meta,(stamp,stamp));return stamp
def still_recorder(camera,item):
 while True:
  with RECORDING_LOCK:enabled=RECORDING_POLICY.get(camera,{}).get('stills',False)
  if not enabled:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera]['stillState']='off'
   time.sleep(1);continue
  try:
   stamp=write_periodic_still(camera,item,fetch_jpeg(item['stillUrl']))
   with RECORDING_LOCK:RECORDING_STATE[camera].update(stillState='recording',lastStillEpoch=stamp,error='')
  except Exception as error:
   with RECORDING_LOCK:RECORDING_STATE[camera].update(stillState='retrying',error=str(error)[:160])
  for _ in range(30):
   time.sleep(1)
   with RECORDING_LOCK:
    if not RECORDING_POLICY.get(camera,{}).get('stills',False):break
def finish_video(process,temp,final):
 try:
  if process.stdin:process.stdin.close()
  process.wait(timeout=12)
 except Exception:
  process.terminate()
  try:process.wait(timeout=4)
  except Exception:process.kill()
 if temp.is_file() and temp.stat().st_size>1024:os.replace(temp,final);return True
 temp.unlink(missing_ok=True);return False
def video_recorder(camera,item):
 while True:
  with RECORDING_LOCK:enabled=RECORDING_POLICY.get(camera,{}).get('video',False)
  if not enabled:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera]['videoState']='off'
   time.sleep(1);continue
  root=Path(CFG['videos']);root.mkdir(parents=True,exist_ok=True);stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S');final=root/f'dvr-{camera}-{stamp}.mkv';temp=final.with_suffix('.mkv.partial');process=None;started=time.monotonic();frames=0
  try:
   process=subprocess.Popen(['/usr/bin/ffmpeg','-hide_banner','-loglevel','error','-f','image2pipe','-framerate','2','-vcodec','mjpeg','-i','pipe:0','-an','-c:v','copy','-f','matroska',str(temp)],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
   with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='recording',videoFile=final.name,error='')
   while time.monotonic()-started<300:
    with RECORDING_LOCK:
     if not RECORDING_POLICY.get(camera,{}).get('video',False):break
    try:
     process.stdin.write(fetch_jpeg(item['stillUrl']));process.stdin.flush();frames+=1
     with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='recording',frames=frames,error='')
    except Exception as error:
     with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='retrying',error=str(error)[:160])
    time.sleep(.5)
   saved=finish_video(process,temp,final);process=None
   if saved:
    with RECORDING_LOCK:RECORDING_STATE[camera].update(lastVideoEpoch=time.time(),videoState='segment saved')
  except Exception as error:
   if process is not None:finish_video(process,temp,final)
   with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='retrying',error=str(error)[:160])
   time.sleep(3)
def start_recorders():
 load_recording_policy()
 for camera,item in recorder_catalog().items():
  threading.Thread(target=still_recorder,args=(camera,item),daemon=True,name='dvr-still-'+camera).start()
  threading.Thread(target=video_recorder,args=(camera,item),daemon=True,name='dvr-video-'+camera).start()
def status():
 with LOCK:data=json.loads(json.dumps(STATE));data['localFiles']=len(FILES)
 recording=recording_status();data.update(camera=CFG['camera'],localFallback=True,recordingActive=any(item['video'] or item['stills'] for item in recording['cameras']),recordingNote=recording['note'],recording=recording)
 if CFG.get('central'):
  try:
   with external() as root:
    s=os.statvfs(root);data['drive']={'available':True,'totalBytes':s.f_blocks*s.f_frsize,'freeBytes':s.f_bavail*s.f_frsize}
  except Exception as e:data.update(mode='local-fallback',message=str(e)+'; local captures continue',drive={'available':False})
  with database() as db:data['mirrored']=db.execute('SELECT COUNT(*) FROM files').fetchone()[0]
 return data
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def json(self,data,status=200):
  body=json.dumps(data).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
 def file(self,path,download=False,verify=False):
  if path.is_symlink():raise OSError('Unsafe file')
  self.connection.settimeout(10)
  with path.open('rb') as f:
   size=os.fstat(f.fileno()).st_size
   if not 0<size<=MAX_FILE:raise OSError('Unsafe size')
   checksum=digest(path) if verify else None
   self.send_response(200);self.send_header('Content-Length',str(size));self.send_header('Content-Type','image/jpeg' if path.suffix=='.jpg' else 'application/json' if path.suffix=='.json' else 'application/octet-stream')
   if verify:self.send_header('X-Content-SHA256',checksum)
   if download:self.send_header('Content-Disposition','attachment; filename="'+path.name+'"')
   self.end_headers();shutil.copyfileobj(f,self.wfile,256*1024)
 def do_GET(self):
  parsed=urllib.parse.urlsplit(self.path);q=urllib.parse.parse_qs(parsed.query)
  prefix=CFG.get('publicPath','')
  if prefix:
   if not parsed.path.startswith(prefix + '/'):
    return self.json({'error':'Not found'},404)
   parsed=parsed._replace(path=parsed.path[len(prefix):] or '/')
  try:
   if parsed.path=='/storage/buffered' and LOCAL_RECORDER:return self.json(LOCAL_RECORDER.status(q.get('id',[''])[0]))
   if parsed.path=='/storage/buffered/capabilities' and prefix and LOCAL_RECORDER:return self.json(LOCAL_RECORDER.capabilities())
   if parsed.path=='/status':return self.json(status())
   if parsed.path=='/recording':return self.json(recording_status())
   if parsed.path in ('/manifest','/storage/manifest'):return self.json(manifest(q.get('cursor',[''])[0],recent=q.get('recent',['0'])[0]=='1'))
   if parsed.path in ('/export','/storage/export'):
    with LOCK:item=FILES.get(q.get('id',[''])[0])
    if not item:return self.json({'error':'Source not available yet; retry'},404)
    path=safe_source(item['kind'],item['name']);s=path.stat()
    if s.st_mtime_ns!=item['mtime'] or s.st_size!=item['bytes']:return self.json({'error':'Source updated; retry after refresh'},409)
    return self.file(path,verify=True)
   if not CFG.get('central'):return self.json({'error':'Central library lives on Pi 4'},404)
   if parsed.path=='/list':
    camera=q.get('camera',[''])[0];kind=q.get('kind',['photos'])[0];offset=max(0,int(q.get('offset',['0'])[0]))
    with database() as db:
     where="kind=? AND (name LIKE '%.jpg')" if kind=='photos' else "kind=? AND (name LIKE '%.mp4' OR name LIKE '%.mkv' OR name LIKE '%.webm' OR name LIKE '%.avi')";args=[kind]
     if camera:where+=' AND camera=?';args.append(camera)
     # Show originals once; companion copies/metadata remain downloadable by ID.
     where+=" AND name NOT LIKE '%.companion.jpg'"
     total=db.execute('SELECT COUNT(*) FROM files WHERE '+where,args).fetchone()[0]
     items=[dict(r) for r in db.execute('SELECT camera,id,name,kind,bytes,epoch,path FROM files WHERE '+where+' ORDER BY epoch DESC LIMIT 24 OFFSET ?',args+[offset])]
    return self.json({'items':items,'total':total,'offset':offset})
   if parsed.path=='/media':
    with database() as db:row=db.execute('SELECT * FROM files WHERE camera=? AND id=?',(q.get('camera',[''])[0],q.get('id',[''])[0])).fetchone()
    if not row:return self.json({'error':'Not indexed'},404)
    try:
     with external() as root:
      rel=Path(row['path'])
      if rel.is_absolute() or '..' in rel.parts:raise OSError('Unsafe indexed path')
      path=root/rel
      if any((root/Path(*rel.parts[:i])).is_symlink() for i in range(1,len(rel.parts)+1)):raise OSError('Unsafe indexed file')
      return self.file(path,q.get('download',['0'])[0]=='1')
    except OSError:
     # Local camera originals remain reachable when the IODD is detached.
     if row['camera']==CFG['camera']:return self.file(safe_source(row['kind'],row['name']),q.get('download',['0'])[0]=='1')
     source=next(s for s in CFG['sources'] if s['camera']==row['camera'])
     with urllib.request.urlopen(source['url']+'/storage/export?id='+row['id'],timeout=15) as r:
      self.send_response(200);self.send_header('Content-Type',r.headers.get('Content-Type','application/octet-stream'));self.send_header('Content-Length',r.headers['Content-Length'])
      if q.get('download',['0'])[0]=='1':self.send_header('Content-Disposition','attachment; filename="'+row['name']+'"')
      self.end_headers();shutil.copyfileobj(r,self.wfile,256*1024)
     return
   self.json({'error':'Not found'},404)
  except (BrokenPipeError,ConnectionResetError):pass
  except Exception:self.json({'error':'Media temporarily unavailable; original remains on the source camera. Please retry.'},503)
 def do_POST(self):
  if CFG.get('readOnlySource') is True and LOCAL_RECORDER is None:return self.json({'error':'Archive source is read-only'},403)
  parsed=urllib.parse.urlsplit(self.path);prefix=CFG.get('publicPath','')
  if prefix:
   if not parsed.path.startswith(prefix+'/'):return self.json({'error':'Not found'},404)
   parsed=parsed._replace(path=parsed.path[len(prefix):] or '/')
  if LOCAL_RECORDER and prefix and parsed.path in ('/storage/buffered','/storage/buffered/stop','/storage/buffered/ack'):
   try:
    length=int(self.headers.get('Content-Length','0'))
    if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json' or not 1<=length<=8192:return self.json({'error':'Expected a small JSON request'},415)
    data=json.loads(self.rfile.read(length))
    if not isinstance(data,dict):raise ValueError('Expected an object')
    if parsed.path.endswith('/stop'):result=LOCAL_RECORDER.stop(data.get('id'))
    elif parsed.path.endswith('/ack'):result=LOCAL_RECORDER.acknowledge(data.get('id'),data.get('files'))
    else:result=LOCAL_RECORDER.start(data)
    scan();return self.json(result)
   except (ValueError,TypeError,UnicodeError) as error:return self.json({'error':str(error)[:300]},400)
   except Exception as error:return self.json({'error':str(error)[:300]},503)
  if CFG.get('readOnlySource') is True:return self.json({'error':'Archive source is read-only'},403)
  if parsed.path!='/recording':return self.json({'error':'Not found'},404)
  try:
   length=int(self.headers.get('Content-Length','0'))
   if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json' or not 1<=length<=512:return self.json({'error':'Expected a small JSON request'},415)
   data=json.loads(self.rfile.read(length));return self.json(set_recording(data.get('camera'),data.get('kind'),data.get('enabled')))
  except (ValueError,TypeError,UnicodeError):return self.json({'error':'Invalid recording request'},400)
  except Exception:return self.json({'error':'Could not update DVR recording'},503)
def main():
 global CFG,LOCAL_RECORDER
 CFG=json.loads(CONFIG.read_text());BASE.mkdir(parents=True,exist_ok=True)
 if CFG.get('bufferedVideo') is True and CFG.get('publicPath'):
  from local_recording import LocalRecorder
  LOCAL_RECORDER=LocalRecorder(CFG['videos'],BASE)
 start_recorders();threading.Thread(target=scan_loop,daemon=True).start();threading.Thread(target=worker,daemon=True).start()
 ThreadingHTTPServer(('0.0.0.0',8098),Handler).serve_forever()
if __name__=='__main__':main()
