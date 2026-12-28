"""Camera library: local-first storage, verified external mirror, bounded exports.

Runs separately from capture so disk/network trouble cannot stop the camera.
Only finalized files are exported. Central local DVR spools are released only
after a read-back verified external copy; event pipeline sources are retained
until processed or explicitly cleared by the user.
"""
import argparse,concurrent.futures,contextlib,hashlib,io,ipaddress,json,math,os,re,shutil,socket,sqlite3,stat,subprocess,threading,time,urllib.parse,urllib.request,uuid
import archive_retention
import media_orientation
import buffered_dvr
import detection_quality
import analysis_sampling
import library_query
import person_alerts
import coral_jobs
import library_items
import library_workload
import library_lifecycle
import library_locations
import motion_monitor
from collections import deque
from PIL import Image
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path,PurePosixPath

BASE=Path('/var/lib/camera-storage');CONFIG=Path('/etc/camera-storage.json')
THUMB_CACHE=BASE/'video-thumbnails';PLAY_CACHE=BASE/'video-playback'
LOCK=threading.RLock();FILES={};STATE={'mode':'starting','message':'Indexing local captures','sources':{}};CFG={};CURSORS={}
LIBRARY_LOCK=threading.RLock()
IMPORT_TURNS=threading.Condition();IMPORT_QUEUE=deque()
MEDIA_LOCKS_GUARD=threading.Lock();MEDIA_LOCKS={};THUMB_WORKERS=threading.BoundedSemaphore(3);PLAY_WORKERS=threading.BoundedSemaphore(1)
PLAY_JOBS_LOCK=threading.Lock();PLAY_JOBS={};MAX_PLAY_JOBS=4
RECORDING_LOCK=threading.RLock();RECORDING_POLICY={};RECORDING_STATE={}
RECORDING_POLICY_FILE=BASE/'recording-policy.json'
CAMERA_PAGE_REGISTRY=BASE/'camera-page-registry.json'
NATIVE_STREAM_LOCK=threading.Lock();NATIVE_STREAM_CACHE={}
CAMERA_ACTION_LOCKS_GUARD=threading.Lock();CAMERA_ACTION_LOCKS={}
ORIENTATION_CACHE_LOCK=threading.RLock();ORIENTATION_CACHE={}
DISCOVERY_LOCK=threading.Lock()
DISCOVERY_SCAN_LOCK=threading.Lock()
DISCOVERY_SCAN_STATE={'running':False,'startedEpoch':0,'completedEpoch':0,'error':'','nodes':[]}
DISCOVERY_INTERVAL_SECONDS=60
DISCOVERED_NODE_CACHE={}
PURGE_LOCK=threading.Lock()
PURGE_STATE_LOCK=threading.Lock()
PURGE_STATE={'id':'','state':'idle','message':'','camera':'','progress':0,'total':0,'deletedFiles':0,'deletedBytes':0,'error':''}
RETENTION_STATE_LOCK=threading.Lock()
RETENTION_STATE={'id':'','state':'idle','message':'','origin':'','retentionDays':0,'cutoffEpoch':0,'progress':0,'total':0,'deletedFiles':0,'deletedBytes':0,'error':''}
RETENTION_CONFIG=BASE/'archive-retention.json'
RETENTION_SCHEDULE_STATE=BASE/'archive-retention-schedule.json'
LOCAL_CAMERA_HOST_LABEL='Raspberry Pi 4'
MAX_FILE=8*1024**3
def digest(path):
 h=hashlib.sha256()
 with path.open('rb') as f:
  for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
 return h.hexdigest()
def roots():return {'photos':Path(CFG['photos']), 'videos':Path(CFG['videos'])}
def local_camera_node_enabled():
 # Administrator configuration only. A camera-free coordinator can still
 # import its own configured recorder spools without claiming a local camera.
 value=CFG.get('localCameraNode',True)
 if not isinstance(value,bool):raise ValueError('localCameraNode must be true or false')
 return value
def validate_storage_role():
 local_camera_node_enabled()
 value=CFG.get('readOnlySource',False)
 if not isinstance(value,bool):raise ValueError('readOnlySource must be true or false')
 if value and (CFG.get('central') or CFG.get('recorders')):
  raise ValueError('A read-only source cannot be central or own recorders')
def import_sources():
 local=[(CFG['camera'],None)] if local_camera_node_enabled() or recorder_catalog() else []
 return local+[(item['camera'],item['url']) for item in CFG.get('sources',[])]
def configured_camera_ids():
 ids={str(CFG.get('camera',''))} if local_camera_node_enabled() else set()
 ids.update(str(item.get('camera','')) for item in CFG.get('sources',[]) if isinstance(item,dict))
 ids.update(str(item.get('camera','')) for item in CFG.get('recorders',[]) if isinstance(item,dict))
 try:
  pages=json.loads(CAMERA_PAGE_REGISTRY.read_text())
  if isinstance(pages,dict):ids.update(str(item.get('archiveCameraId','')) for item in pages.values() if isinstance(item,dict))
 except (OSError,ValueError,TypeError):pass
 return {camera for camera in ids if re.fullmatch(r'[a-z0-9_-]{1,40}',camera)}

def source_camera_identity_known(db,identity):
 # Former local spools can retain native IDs predating the page registry.
 # Trust only configured IDs or namespaces already present in this catalog.
 if not re.fullmatch(r'[a-z0-9_-]{1,40}',identity):return False
 if identity in configured_camera_ids():return True
 tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
 for table in ('files','library_cloud_copies','library_item_deletions','archive_retention_tombstones'):
  if table in tables and db.execute('SELECT 1 FROM '+table+' WHERE camera=? LIMIT 1',(identity,)).fetchone():return True
 return False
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
   camera=CFG['camera']
   if kind=='videos':
    video_match=re.match(r'(?:dvr|motion|manual)-(.+)-\d{8}-\d{6}(?:-[A-Za-z0-9]+)?\.[A-Za-z0-9]+$',name)
    if video_match and re.fullmatch(r'[a-z0-9_-]{1,40}',video_match.group(1)):camera=video_match.group(1)
   if kind=='photos' and name.endswith(('.jpg','.json')):
    try:
     metadata=json.loads((p.with_suffix('.json') if name.endswith('.jpg') else p).read_text())
     camera_id=str(metadata.get('cameraId',''))
     if not re.fullmatch(r'[a-z0-9_-]{1,40}',camera_id) and name.endswith('.json'):
      original_stem=re.sub(r'\.(?:companion\.analysis|analysis|companion)\.json$','',name)
      original_meta=root/(original_stem+'.json')
      if original_meta.is_file() and original_meta!=p:
       camera_id=str(json.loads(original_meta.read_text()).get('cameraId',''))
     if re.fullmatch(r'[a-z0-9_-]{1,40}',camera_id):camera=camera_id
    except (OSError,ValueError,TypeError):pass
   key=hashlib.sha256((kind+'/'+name+'/'+str(s.st_mtime_ns)).encode()).hexdigest()
   items[key]={'id':key,'name':name,'kind':kind,'bytes':s.st_size,'mtime':s.st_mtime_ns,'epoch':s.st_mtime,'camera':camera}
 with LOCK:FILES.clear();FILES.update(items)
 return items
def manifest(cursor='',limit=150,recent=False):
 with LOCK:items=[dict(v) for k,v in sorted(FILES.items()) if k>cursor]
 if recent:items.sort(key=lambda x:x['epoch'],reverse=True)
 batch=items[:24 if recent else limit]
 return {'camera':CFG['camera'],'items':batch,'next':batch[-1]['id'] if len(items)>limit else None,'total':len(FILES)}

@contextlib.contextmanager
def external(require_reserve=True):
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
  if require_reserve and os.statvfs(root).f_bavail*os.statvfs(root).f_frsize < CFG.get('reserveBytes',2*1024**3):raise OSError('IODD reserve reached; retaining local copies')
  yield root
 finally:
  if child is not None:os.close(child)
  if descriptor is not None:os.close(descriptor)
@contextlib.contextmanager
def database():
 db=sqlite3.connect(BASE/'catalog.sqlite',timeout=10);db.row_factory=sqlite3.Row
 db.execute('PRAGMA journal_mode=WAL');db.execute('PRAGMA synchronous=FULL')
 db.execute('CREATE TABLE IF NOT EXISTS files(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,epoch REAL,path TEXT,sha TEXT,PRIMARY KEY(camera,id))')
 # Coral results are catalog metadata keyed to the exact immutable media ID.
 # They live beside neither the JPEG nor the video, so analysis can never
 # rewrite source media and an archive purge can remove results by device.
 db.execute('CREATE TABLE IF NOT EXISTS media_analysis(camera TEXT,id TEXT,source_sha TEXT,source_bytes INTEGER,source_mtime INTEGER,payload TEXT,updated_epoch REAL,PRIMARY KEY(camera,id))')
 # Independent provider results can coexist with Coral without taking over its
 # established queue or modifying any archived image/video bytes.
 db.execute('CREATE TABLE IF NOT EXISTS media_source_analysis(camera TEXT,id TEXT,provider TEXT,source_sha TEXT,source_bytes INTEGER,source_mtime INTEGER,payload TEXT,updated_epoch REAL,PRIMARY KEY(camera,id,provider))')
 db.execute('CREATE TABLE IF NOT EXISTS media_orientation(camera TEXT,id TEXT,source_sha TEXT,source_bytes INTEGER,source_mtime INTEGER,payload TEXT,PRIMARY KEY(camera,id))')
 # Retention tombstones prevent old source-spool items from being silently
 # re-copied into the archive during the next periodic synchronization pass.
 db.execute('CREATE TABLE IF NOT EXISTS archive_retention_tombstones(camera TEXT,id TEXT,name TEXT,kind TEXT,bytes INTEGER,mtime INTEGER,expired_epoch REAL,created_epoch REAL,PRIMARY KEY(camera,id))')
 try:
  yield db
  db.commit()
 except BaseException:
  db.rollback();raise
 finally:db.close()
def request_json(url,timeout=8):
 with urllib.request.urlopen(url,timeout=timeout) as r:return json.loads(r.read(5*1024*1024))
def ensure_dirs(root,parts):
 p=root
 for part in parts:
  p=p/part
  if p.is_symlink():raise OSError('Unsafe library directory')
  p.mkdir(exist_ok=True)
 return p
def _fsync_directory(path):
 if os.name=='nt':return
 fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
 try:os.fsync(fd)
 finally:os.close(fd)
def _drop_manifest_item(item):
 with LOCK:FILES.pop(str(item.get('id','')),None)
def _prune_verified_local_video(camera,item,dest,sha,rehash=False):
 """Remove a local video spool only after its indexed external copy is verified."""
 name=str(item.get('name',''))
 if not CFG.get('central') or item.get('kind')!='videos' or Path(name).suffix.lower() not in ('.mkv','.mp4','.webm','.avi') or name.endswith('.partial'):return False
 source=safe_source('videos',name)
 if not source or source.is_symlink() or not source.is_file() or dest.is_symlink() or not dest.is_file():return False
 try:
  info=source.stat()
  if info.st_size!=int(item['bytes']) or info.st_mtime_ns!=int(item['mtime']) or time.time()-info.st_mtime<60:return False
  if dest.stat().st_size!=info.st_size or not re.fullmatch(r'[a-f0-9]{64}',str(sha or '')):return False
  if rehash and (digest(source)!=sha or digest(dest)!=sha):return False
  current=source.stat()
  if current.st_ino!=info.st_ino or current.st_dev!=info.st_dev or current.st_size!=info.st_size or current.st_mtime_ns!=info.st_mtime_ns:return False
  source.unlink();_fsync_directory(source.parent);_drop_manifest_item(item);return True
 except OSError:return False
def _prune_archived_dvr_still_bundle(db,camera,item):
 """Prune only this service's stills after both JPEG and metadata are archived.

 Event/history images remain in the event pipeline for companion/Coral work.
 """
 if not CFG.get('central') or item.get('kind')!='photos':return False
 name=str(item.get('name',''))
 if name.endswith('.jpg'):stem=name[:-4]
 elif name.endswith('.json'):stem=name[:-5]
 else:return False
 image_name,meta_name=stem+'.jpg',stem+'.json'
 try:
  metadata_path=safe_source('photos',meta_name)
  if metadata_path is None:return False
  metadata=json.loads(metadata_path.read_text())
 except (OSError,ValueError,TypeError):return False
 if metadata.get('source') not in ('dvr-periodic-still','dvr-motion-still') or str(metadata.get('cameraId',''))!=camera:return False
 rows={row['name']:row for row in db.execute("SELECT * FROM files WHERE camera=? AND kind='photos' AND name IN (?,?)",(camera,image_name,meta_name))}
 if set(rows)!={image_name,meta_name}:return False
 local=[]
 try:
  with external() as root:
   for file_name in (image_name,meta_name):
    row=rows[file_name];path=safe_source('photos',file_name)
    rel=Path(row['path'])
    if rel.is_absolute() or '..' in rel.parts or any((root/Path(*rel.parts[:i])).is_symlink() for i in range(1,len(rel.parts)+1)):return False
    archive=root/rel
    if path is None or path.is_symlink() or not path.is_file() or archive.is_symlink() or not archive.is_file():return False
    info=path.stat()
    if info.st_size!=row['bytes'] or info.st_mtime_ns!=row['mtime'] or archive.stat().st_size!=row['bytes']:return False
    sha=row['sha']
    if not re.fullmatch(r'[a-f0-9]{64}',str(sha or '')) or digest(path)!=sha or digest(archive)!=sha:return False
    local.append((path,row['id'],info))
  for path,_,info in local:
   current=path.stat()
   if current.st_ino!=info.st_ino or current.st_dev!=info.st_dev or current.st_size!=info.st_size or current.st_mtime_ns!=info.st_mtime_ns:return False
  for path,media_id,_ in local:
   path.unlink();_drop_manifest_item({'id':media_id})
  _fsync_directory(local[0][0].parent)
  return True
 except OSError:return False
def _copy_item_unlocked(db,camera,item,remote=None):
 if not re.fullmatch('[a-z0-9_-]{1,40}',camera) or not re.fullmatch('[a-f0-9]{64}',item['id']):raise ValueError('Invalid camera/item')
 if item['kind'] not in ('photos','videos') or not re.fullmatch(r'[A-Za-z0-9_.-]{1,180}',item['name']) or '..' in item['name']:raise ValueError('Unsafe name')
 if not 0<int(item['bytes'])<=MAX_FILE:raise ValueError('Unsafe size')
 tombstone=db.execute('SELECT name,kind,bytes,mtime FROM archive_retention_tombstones WHERE camera=? AND id=?',(camera,item['id'])).fetchone()
 if tombstone:
  if (tombstone['name']==item['name'] and tombstone['kind']==item['kind']
      and int(tombstone['bytes'])==int(item['bytes']) and int(tombstone['mtime'])==int(item['mtime'])):
   return False
  db.execute('DELETE FROM archive_retention_tombstones WHERE camera=? AND id=?',(camera,item['id']))
 old=db.execute('SELECT * FROM files WHERE camera=? AND id=?',(camera,item['id'])).fetchone()
 with external() as root:
  date=datetime.fromtimestamp(item['epoch'],timezone.utc).strftime('%Y-%m-%d')
  folder=ensure_dirs(root,[camera,item['kind'],date]);versioned=item['id'][:16]+'-'+item['name'];dest=folder/versioned;rel=f"{camera}/{item['kind']}/{date}/{versioned}"
  if dest.is_symlink():raise OSError('Unsafe target')
  if old and old['mtime']==item['mtime'] and old['bytes']==item['bytes'] and old['path']==rel and dest.is_file() and dest.stat().st_size==item['bytes']:
   if remote is None and item['kind']=='videos':_prune_verified_local_video(camera,item,dest,old['sha'],rehash=True)
   elif remote is None and item['kind']=='photos':_prune_archived_dvr_still_bundle(db,camera,item)
   return False
  if shutil.disk_usage(root).free < CFG.get('reserveBytes',2*1024**3)+item['bytes']:raise OSError('IODD free-space reserve reached')
  temp=folder/('.'+item['id']+'.'+uuid.uuid4().hex+'.partial')
  try:
   if remote:
    # A Pi3 may need tens of seconds to hash a finalized 1-GB original before
    # sending its verified-export headers. Keep a bounded budget for that work.
    source=urllib.request.urlopen(remote+'/storage/export?id='+item['id'],timeout=120)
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
   person_alerts.on_import(db,globals(),root,camera,item['name'],item['kind'],item['epoch'],item['id'],expected)
   if remote is None and item['kind']=='videos':_prune_verified_local_video(camera,item,dest,expected)
   elif remote is None and item['kind']=='photos':_prune_archived_dvr_still_bundle(db,camera,item)
   return True
  finally:temp.unlink(missing_ok=True)
def copy_item(db,camera,item,remote=None):
 # FIFO admission prevents one host's large backfill from repeatedly winning
 # the library mutex ahead of a waiting camera. The deletion/copy guard still
 # covers the ENTIRE verified transfer; SQLite stays on its owning thread.
 ticket=object()
 with IMPORT_TURNS:
  IMPORT_QUEUE.append(ticket)
  try:
   while IMPORT_QUEUE[0] is not ticket:IMPORT_TURNS.wait()
  except BaseException:
   IMPORT_QUEUE.remove(ticket);IMPORT_TURNS.notify_all();raise
 try:
  with LIBRARY_LOCK:return _copy_item_unlocked(db,camera,item,remote)
 finally:
  with IMPORT_TURNS:
   assert IMPORT_QUEUE.popleft() is ticket
   IMPORT_TURNS.notify_all()
def sync_source(db,camera,url=None):
 copied=0;cursor=CURSORS.get(camera,'');seen=0
 source=next((entry for entry in CFG.get('sources',[]) if isinstance(entry,dict) and entry.get('camera')==camera),{}) if url else {}
 def import_item(item):
  identity=buffered_dvr.item_camera(CFG,camera,item) if url else item.get('camera',camera)
  if url and source.get('preserveCameraIds') is True:
   identity=str(item.get('camera',''))
   if not source_camera_identity_known(db,identity):raise ValueError('Unknown source camera archive identity')
  if url and item.get('bufferJob') and identity not in configured_camera_ids():raise ValueError('Unknown source camera archive identity')
  changed=copy_item(db,identity,item,url)
  if url and buffered_dvr.source(CFG,camera) and item.get('bufferJob'):
   try:
    with LIBRARY_LOCK:buffered_dvr.acknowledge(db,url,item,external,digest)
   except (OSError,ValueError):pass # Retain source and retry acknowledgement next pass.
  return changed
 recent=request_json(url+'/storage/manifest?recent=1') if url else manifest(recent=True)
 if recent.get('camera')!=camera:raise OSError('Camera identity mismatch')
 with LOCK:STATE['sources'][camera]={'state':'syncing recent','indexed':recent['total'],'checked':0,'copiedThisPass':0}
 for recent_index,item in enumerate(recent['items']):
  copied+=bool(import_item(item))
  with LOCK:STATE['sources'][camera].update(checked=recent_index+1,copiedThisPass=copied)
 for _ in range(1):
  page=request_json(url+'/storage/manifest?cursor='+cursor) if url else manifest(cursor)
  if page.get('camera')!=camera:raise OSError('Camera identity mismatch')
  with LOCK:STATE['sources'][camera]={'state':'syncing','indexed':page['total'],'checked':seen,'copiedThisPass':copied}
  for item in page['items']:
   copied+=bool(import_item(item));seen+=1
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
    with LOCK:STATE.update(mode='external',message='IODD available; finalized local videos are pruned after verified archival; event pipeline files are retained until resolved',path='/srv/camera-dvr/camera-library')
    def sync_one(camera,url):
     try:
      with database() as db:sync_source(db,camera,url)
     except Exception as e:
      with LOCK:STATE['sources'][camera]={'state':'retrying','message':str(e)[:200],'localOriginalsRetained':True}
    tasks=[]
    for camera,url in import_sources():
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
def _local_camera_interface_urls():
 """List this host's own active private IPv4 URLs for alias deduplication."""
 try:
  result=subprocess.run(['ip','-j','-4','addr','show','scope','global'],capture_output=True,text=True,timeout=2,check=True)
  interfaces=json.loads(result.stdout)
 except (OSError,subprocess.SubprocessError,ValueError,TypeError):return []
 ignored=('lo','docker','br-','veth','virbr','tailscale','wg','tun','zt','podman')
 urls=set()
 for interface in interfaces:
  name=str(interface.get('ifname','')).lower()
  if not name or name.startswith(ignored) or interface.get('operstate') not in ('UP','UNKNOWN'):continue
  for address in interface.get('addr_info',[]):
   if address.get('family')!='inet' or address.get('scope')!='global':continue
   try:
    host=ipaddress.ip_address(address.get('local',''))
    if host.is_private and not (host.is_loopback or host.is_link_local or host.is_multicast):urls.add('http://'+str(host))
   except (ValueError,TypeError):continue
 return sorted(urls)


def _local_camera_subnet_hosts():
 """Return bounded private-LAN IPv4 candidates from this host's active links."""
 try:
  result=subprocess.run(['ip','-j','-4','addr','show','scope','global'],capture_output=True,text=True,timeout=2,check=True)
  interfaces=json.loads(result.stdout)
 except (OSError,subprocess.SubprocessError,ValueError,TypeError):return set()
 ignored=('lo','docker','br-','veth','virbr','tailscale','wg','tun','zt','podman')
 networks=set();local_addresses=set()
 for interface in interfaces:
  name=str(interface.get('ifname','')).lower()
  if not name or name.startswith(ignored) or interface.get('operstate') not in ('UP','UNKNOWN'):continue
  for address in interface.get('addr_info',[]):
   if address.get('family')!='inet' or address.get('scope')!='global':continue
   try:
    host=ipaddress.ip_address(address.get('local',''))
    prefix=int(address.get('prefixlen',0))
    if not host.is_private or host.is_loopback or host.is_link_local or host.is_multicast or prefix<1 or prefix>32:continue
    local_addresses.add(str(host))
    network=ipaddress.ip_network(f'{host}/{prefix}',strict=False)
    # Never sweep an entire broad routed network. Constrain it to this link's
    # /24; smaller directly attached LANs remain intact.
    if network.num_addresses>256:network=ipaddress.ip_network(f'{host}/24',strict=False)
    networks.add(network)
   except (ValueError,TypeError):continue
 candidates=set()
 for network in networks:
  candidates.update(str(host) for host in network.hosts() if str(host) not in local_addresses)
  if len(candidates)>=512:break
 return set(sorted(candidates)[:512])

def _configured_discovery_nodes():
 return {item['id']:item for item in CFG.get('discoveryNodes',[]) if isinstance(item,dict) and re.fullmatch(r'[a-z0-9-]{1,48}',str(item.get('id',''))) and isinstance(item.get('url'),str) and urllib.parse.urlsplit(item['url']).scheme in ('http','https')}

def _default_discovery_nodes():
 if not local_camera_node_enabled():return {}
 return {'local':{'id':'local','label':LOCAL_CAMERA_HOST_LABEL,'url':'http://127.0.0.1','backendUrl':'http://127.0.0.1','alternateUrls':_local_camera_interface_urls()}}

def discovery_nodes():
 nodes=_default_discovery_nodes()
 nodes.update(_configured_discovery_nodes())
 nodes.update(DISCOVERED_NODE_CACHE)
 return nodes
def node_candidate_urls(node):
 urls=[]
 if node.get('backendUrl'):
  urls.append(str(node['backendUrl']).rstrip('/'))
 else:
  urls.append(str(node['url']).rstrip('/'))
 for alt in node.get('alternateUrls',[]):
  if isinstance(alt,str) and urllib.parse.urlsplit(alt).scheme in ('http','https'):
   cleaned=alt.rstrip('/')
   if cleaned not in urls:urls.append(cleaned)
 return urls

def _browser_camera_base(node,active,capabilities):
 # A local camera agent has a loopback control connection and separate public
 # browser addresses. Never send that internal loopback stream URL to a viewer.
 try:
  host=urllib.parse.urlsplit(active).hostname
  local=host=='localhost' or ipaddress.ip_address(host).is_loopback
 except (ValueError,TypeError):local=False
 if not local:return active.rstrip('/')
 candidates=[node.get('url',''),*node.get('alternateUrls',[])]
 candidates=[url.rstrip('/') for url in candidates if isinstance(url,str) and urllib.parse.urlsplit(url).scheme in ('http','https') and urllib.parse.urlsplit(url).hostname not in ('127.0.0.1','localhost','::1')]
 network=capabilities.get('network',{}) if isinstance(capabilities,dict) else {}
 addresses=network.get('addresses',{}) if isinstance(network,dict) else {}
 primary=addresses.get(network.get('defaultDevice')) if isinstance(addresses,dict) else None
 if isinstance(primary,str):
  for url in candidates:
   if urllib.parse.urlsplit(url).hostname==primary.split('/')[0]:return url
 return candidates[0] if candidates else node.get('url',active).rstrip('/')
def node_request_json(node,path,timeout=2):
 last=None
 for base in node_candidate_urls(node)[:2]:
  try:return base,request_json(base+path,timeout=timeout)
  except Exception as error:last=error
 raise last or OSError('No camera node URL available')
def _camera_control_target(node_id,camera_id):
 if not re.fullmatch(r'[a-z0-9-]{1,48}',str(node_id or '')) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}',str(camera_id or '')):
  raise ValueError('Invalid camera control target')
 page=next((item for item in _camera_page_snapshot() if item.get('node')==node_id and item.get('cameraId')==camera_id and item.get('connected')),None)
 node=discovery_nodes().get(node_id)
 if not page or not node:raise ValueError('This camera is no longer connected')
 return node,page
def archive_camera_id(node_id,camera_id):
 """Stable, per-physical-camera DVR identity without model/host assumptions."""
 material=(str(node_id)+'\0'+str(camera_id)).encode('utf-8','replace')
 return 'camera-'+hashlib.sha256(material).hexdigest()[:24]
def camera_live_settings(node_id,camera_id,body=None):
 node,page=_camera_control_target(node_id,camera_id)
 if body is None:
  result=node_request_json(node,'/controls/live-settings?cameraId='+urllib.parse.quote(camera_id,safe=''),timeout=5)[1]
 else:
  if set(body)!={'node','cameraId','enabled'} or not isinstance(body.get('enabled'),bool):raise ValueError('Invalid live transport preference')
  base=node_candidate_urls(node)[0];origin=_http_origin(base)
  payload=json.dumps({'cameraId':camera_id,'enabled':body['enabled']}).encode()
  request=urllib.request.Request(base+'/controls/live-settings',data=payload,headers={'Content-Type':'application/json','Origin':origin},method='POST')
  with urllib.request.urlopen(request,timeout=6) as response:result=json.loads(response.read(65536))
 if not isinstance(result,dict) or result.get('cameraId')!=camera_id:raise ValueError('Camera live settings identity changed')
 return result

def camera_control_state(node_id,camera_id):
 node,_=_camera_control_target(node_id,camera_id)
 path='/controls/state?cameraId='+urllib.parse.quote(camera_id,safe='')
 _,state=node_request_json(node,path,timeout=2)
 if not isinstance(state,dict) or state.get('cameraId')!=camera_id or not isinstance(state.get('capabilities'),dict):
  raise ValueError('This camera host does not advertise camera movement controls')
 raw_settings=state.get('settings') if isinstance(state.get('settings'),dict) else {}
 keys=('pan_min','pan_max','tilt_min','tilt_max','step','pan_direction','tilt_direction')
 safe_settings={key:raw_settings.get(key) for key in keys if type(raw_settings.get(key)) is int}
 safe_positions=[]
 for item in state.get('positions',[]) if isinstance(state.get('positions'),list) else []:
  if (isinstance(item,dict) and isinstance(item.get('id'),str) and re.fullmatch(r'[a-f0-9]{32}',item['id'])
      and isinstance(item.get('name'),str) and type(item.get('pan')) is int and type(item.get('tilt')) is int):
   safe_positions.append({'id':item['id'],'name':item['name'][:48],'pan':item['pan'],'tilt':item['tilt']})
 return {'cameraId':camera_id,'connected':state.get('connected') is True,
         'capabilities':{'panTilt':state['capabilities'].get('panTilt') is True},
         'pan':state.get('pan') if type(state.get('pan')) is int else None,
         'tilt':state.get('tilt') if type(state.get('tilt')) is int else None,
         'panCenter':state.get('panCenter') if type(state.get('panCenter')) is int else None,
         'tiltCenter':state.get('tiltCenter') if type(state.get('tiltCenter')) is int else None,
         'settings':safe_settings,'positions':safe_positions}
class CameraControlError(Exception):
 def __init__(self,message,status=503):
  super().__init__(message);self.status=status
def _same_site_json_request(headers):
 if headers.get('Content-Type','').split(';')[0].strip()!='application/json':return False
 try:
  origin=urllib.parse.urlsplit(headers.get('Origin',''))
  forwarded=headers.get('X-Forwarded-Host','').split(',',1)[0].strip()
  target=urllib.parse.urlsplit('//'+(forwarded or headers.get('Host','').strip()))
  return bool(origin.scheme in ('http','https') and origin.hostname and target.hostname and
              not origin.path and not origin.query and not origin.fragment and
              origin.username is None and origin.password is None and target.username is None and target.password is None and
              origin.hostname.lower().rstrip('.')==target.hostname.lower().rstrip('.'))
 except ValueError:return False
def camera_control_command(node_id,camera_id,body):
 node,page=_camera_control_target(node_id,camera_id)
 if (page.get('capabilities') or {}).get('panTilt') is not True:raise ValueError('Movement is not available for this camera')
 action=body.get('action')
 command={'action':action,'cameraId':camera_id}
 if action=='move':
  pan,tilt=body.get('pan'),body.get('tilt')
  if type(pan) is not int or type(tilt) is not int:raise ValueError('Integer pan and tilt values are required')
  command.update(pan=pan,tilt=tilt)
 elif action=='save_position':
  name=body.get('name');pan,tilt=body.get('pan'),body.get('tilt')
  if not isinstance(name,str) or not name.strip() or len(name.strip())>48:raise ValueError('View name must be 1â€“48 characters')
  if type(pan) is not int or type(tilt) is not int:raise ValueError('Integer pan and tilt values are required')
  # The camera host owns its calibrated axis limits and persistent preset store.
  command.update(name=name.strip(),pan=pan,tilt=tilt)
 elif action=='go_position':
  view_id=body.get('id')
  if not isinstance(view_id,str) or not re.fullmatch(r'[a-f0-9]{32}',view_id):raise ValueError('Choose a saved view that is still available')
  command['id']=view_id
 elif action!='go_pan_center':
  raise ValueError('Unsupported camera movement command')
 # Center is defined by the host for both axes, never by a client's old tilt.
 payload=json.dumps(command).encode();last=None
 for base in node_candidate_urls(node)[:2]:
  try:
   origin=_http_origin(base)
   if not origin.startswith('http://'):raise ValueError('Camera controls require the hostâ€™s HTTP origin')
   request=urllib.request.Request(base+'/controls/command',data=payload,headers={'Content-Type':'application/json','Origin':origin},method='POST')
   with urllib.request.urlopen(request,timeout=5) as response:
    result=json.loads(response.read(65536))
    if response.status!=200:raise OSError('Camera movement command failed')
   if not isinstance(result,dict):raise OSError('Camera host returned an invalid movement response')
   state={'cameraId':camera_id,'connected':True,'capabilities':{'panTilt':True}}
   for key in ('pan','tilt','panCenter','tiltCenter','settings','positions'):
    if key in result:state[key]=result[key]
   if action=='move':state.update(pan=pan,tilt=tilt)
   return {'ok':True,'command':action,'state':state}
  except ValueError:raise
  except urllib.error.HTTPError as error:
   try:details=json.loads(error.read(4096)).get('error')
   except Exception:details=''
   message=str(details or 'Camera host rejected the movement command')[:180]
   if error.code in (400,403,404,409):raise CameraControlError(message,error.code)
   last=CameraControlError(message,503)
  except Exception as error:last=error
  # Creating a preset is not idempotent: a lost response may hide a successful
  # save. Never repeat it through another address and create a duplicate view.
  if action=='save_position':break
 if isinstance(last,CameraControlError):raise last
 if last:raise CameraControlError('Camera host unavailable: '+str(last)[:120],503)
 raise CameraControlError('Camera host unavailable',503)
def _recorder_id_for_node(node):
 hosts={str(node.get('host',''))}
 # Discovery merges independently verified interfaces of one physical host.
 # Its first responder can differ from the recorder's configured interface.
 for url in (node.get('url'),node.get('backendUrl'),*node.get('alternateUrls',[])):
  if not isinstance(url,str):continue
  try:hosts.add(urllib.parse.urlsplit(url).hostname)
  except (TypeError,ValueError):continue
 for camera,item in recorder_catalog().items():
  try:hostname=urllib.parse.urlsplit(item.get('stillUrl','')).hostname
  except (TypeError,ValueError):continue
  if hostname and hostname in hosts:return camera
  if local_camera_node_enabled() and node.get('id')=='local' and hostname in ('127.0.0.1','localhost'):return camera
 return ''
def _preview_only_live_fields(camera,base):
 if camera.get('previewOnly') is not True:return {}
 preview=camera.get('livePreview')
 if not isinstance(preview,dict):return {}
 value=_valid_native_stream_state(dict(preview,livePreview=preview))
 if not value or not value.get('livePreview'):return {}
 identity=str(camera.get('id',''))
 if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}',identity):return {}
 query='?cameraId='+urllib.parse.quote(identity,safe='')
 return {'liveStreamUrl':base.rstrip('/')+'/controls/live.mjpg'+query,
         'liveVideoUrl':base.rstrip('/')+'/controls/live.mp4'+query,
         'liveVideoCodec':'h264','liveSourceFps':value['fps'],'liveCameraScoped':True}

def _valid_native_stream_state(value):
 if not isinstance(value,dict):return None
 try:
  width=int(value.get('width',0));height=int(value.get('height',0))
  target=float(value.get('targetFps',0) or 0);observed=float(value.get('fps',0) or 0)
 except (TypeError,ValueError,OverflowError):return None
 fps=observed if observed>0 else target
 if width<16 or height<16 or not math.isfinite(fps) or fps<=0:return None
 result={'width':width,'height':height,'fps':round(fps,2),'targetFps':round(target,2)}
 preview=value.get('livePreview')
 if (isinstance(preview,dict) and preview.get('version')==1 and preview.get('codec')=='h264'
     and preview.get('container')=='fragmented-mp4' and preview.get('path')=='/controls/live.mp4'):
  result['livePreview']={'version':1,'codec':'h264','path':'/controls/live.mp4'}
 if (isinstance(preview,dict) and type(preview.get('version')) is int and preview.get('version')==2
     and os.environ.get('CCC_PREVIEW_CAMERA_ID') and value.get('cameraId')==os.environ['CCC_PREVIEW_CAMERA_ID']
     and isinstance(value.get('captureGeneration'),str) and re.fullmatch(r'[0-9a-f]{32}',value['captureGeneration'])
     and preview.get('codec')=='h264' and preview.get('container')=='ccc-h264'
     and preview.get('path')=='/controls/live.h264' and preview.get('timestampUnit')=='microseconds'
     and preview.get('sharedEncoder') is True
     and type(value.get('width')) is int and type(value.get('height')) is int
     and 16<=width<=8192 and 16<=height<=8192 and width%2==0 and height%2==0 and width*height<=16777216
     and preview.get('width')==width and preview.get('height')==height
     and math.isfinite(observed) and 0<observed<=240):
  result['livePreview']={'version':2,'codec':'h264','path':'/controls/live.h264'}
  result['captureGeneration']=value['captureGeneration']
 recording=value.get('recording')
 if (isinstance(recording,dict) and type(recording.get('version')) is int and recording.get('version')==1
     and recording.get('codec') in ('h264','mjpeg') and recording.get('path')=='/controls/recording.mkv'
     and recording.get('container','matroska')=='matroska'
     and not any(isinstance(recording.get(field),bool) for field in ('width','height','targetFps'))):
  try:
   if (int(recording.get('width',0))==width and int(recording.get('height',0))==height
       and math.isfinite(target) and target>0 and float(recording.get('targetFps',0))==target):
    result['recording']={'version':1,'codec':recording['codec'],'path':'/controls/recording.mkv'}
  except (TypeError,ValueError,OverflowError):pass
 return result
def _http_origin(value):
 try:
  parsed=urllib.parse.urlsplit(str(value or ''))
  if parsed.scheme not in ('http','https') or not parsed.hostname:return ''
  host='['+parsed.hostname+']' if ':' in parsed.hostname else parsed.hostname
  if parsed.port:host+=':'+str(parsed.port)
  return urllib.parse.urlunsplit((parsed.scheme,host,'','',''))
 except (TypeError,ValueError):return ''
def _native_video_endpoint(camera,item,force=False):
 """Discover a source's native MJPEG stream without camera-model assumptions."""
 now=time.monotonic()
 with NATIVE_STREAM_LOCK:
  cached=NATIVE_STREAM_CACHE.get(camera)
  if not force and cached and now-cached['checked']<cached['ttl']:return cached.get('value')
 source=next((entry for entry in CFG.get('sources',[]) if entry.get('camera')==camera),None)
 page=next((entry for entry in _camera_page_snapshot() if entry.get('recorderId')==camera and entry.get('connected') and entry.get('selected')),None)
 # The central archive URL may point at its own storage API (for example,
 # port 8098), not at the camera portal. Discovery can still be warming after
 # a service restart, so also derive the portal origin from the recorder's
 # configured still URL. This is the same physical host but its camera API.
 bases=[]
 for candidate in ((page or {}).get('url'),_http_origin((page or {}).get('liveStreamUrl')),
                   _http_origin(item.get('stillUrl')),_http_origin((source or {}).get('stillUrl')),
                   (source or {}).get('cameraUrl'),(source or {}).get('controlUrl'),
                   _http_origin((source or {}).get('url'))):
  base=str(candidate or '').rstrip('/')
  if base and base not in bases:bases.append(base)
 stream_url=item.get('videoUrl') or item.get('streamUrl') or (source or {}).get('videoUrl') or (source or {}).get('streamUrl') or (page or {}).get('liveStreamUrl')
 state_url=item.get('videoStateUrl') or (source or {}).get('videoStateUrl')
 value=None
 for base in bases:
  candidate_stream=stream_url or base+'/controls/stream.mjpg'
  candidate_state=state_url or base+'/controls/video-state'
  if not isinstance(candidate_stream,str) or not isinstance(candidate_state,str):continue
  try:
   state=_valid_native_stream_state(request_json(candidate_state,timeout=1.2))
   if state:
    value={'url':candidate_stream,'state':state}
    if state.get('recording'):
     # Pi companions advertise their fixed native routes on the portal that
     # answered the capability probe, not the retired configured MJPEG port.
     origin=_http_origin(candidate_state) if state['recording']['codec']=='mjpeg' else _http_origin(candidate_stream)
     if origin and state['recording']['codec']=='mjpeg':value['url']=origin+'/controls/stream.mjpg'
     if origin:value['recordingUrl']=origin+state['recording']['path']
    break
  except Exception:pass
 with NATIVE_STREAM_LOCK:NATIVE_STREAM_CACHE[camera]={'checked':now,'ttl':4 if value else 12,'value':value}
 return value
def _native_ffmpeg_command(stream,temp,encoder='h264_v4l2m2m'):
 if stream.get('recordingUrl'):
  # Preserve source packet timestamps, without JPEG decode, FPS padding or
  # re-encoding on the archive host. Capability paths stay on the same camera.
  probe=['-probesize','32768','-fpsprobesize','0','-analyzeduration','0'] if stream.get('state',{}).get('recording',{}).get('codec')=='mjpeg' else []
  return ['/usr/bin/ffmpeg','-hide_banner','-loglevel','error','-y',
          '-stats_period','0.1','-progress','pipe:2','-nostats',
          '-rw_timeout','3000000',*probe,'-i',stream['recordingUrl'],
          '-map','0:v:0','-an','-c:v','copy','-f','matroska',str(temp)]
 # Use the selected per-camera output rate, not the latest rolling measurement.
 # The latter can fluctuate when transport drops or bunches frames.
 # Wall-clock demux PTS can collide within one input-frame tick. Preserve each
 # fresh exposure at least one tick apart while retaining longer real gaps.
 state=stream['state'];fps=f'{float(state.get("targetFps") or state["fps"]):g}'
 return ['/usr/bin/ffmpeg','-hide_banner','-loglevel','error','-y',
         '-f','image2pipe','-framerate',fps,'-use_wallclock_as_timestamps','1','-vcodec','mjpeg','-i','pipe:0',
         '-map','0:v:0','-an','-vf',f"setpts='if(eq(N,0),0,max(PTS-STARTPTS,PREV_OUTPTS+1))',fps=fps={fps}:round=near,format=yuv420p",
         '-fps_mode','cfr','-r',fps,'-c:v',encoder,
         '-b:v','20000000','-maxrate','25000000','-bufsize','40000000','-g',fps,
         '-f','matroska',str(temp)]
def _encoded_stream_monitor(process,stop,state):
 """Track copied video packets while draining bounded encoder diagnostics."""
 try:
  while True:
   line=process.stderr.readline(4096)
   if not line:break
   line=line.decode('utf-8','replace').strip() if isinstance(line,bytes) else line.strip()
   if line.startswith('frame='):
    try:frames=max(0,int(line.split('=',1)[1]))
    except (ValueError,TypeError):continue
    with state['lock']:
     state['frames']=frames;state['outputFrames']=frames;state['lastFrameAt']=time.monotonic()
     if frames and not state.get('firstOutputEpoch'):state['firstOutputEpoch']=time.time()
   elif line and '=' not in line:
    with state['lock']:state['error']=line[-240:]
 except (OSError,ValueError) as error:
  with state['lock']:state['error']=str(error)[:240]

def start_native_stream(stream,temp):
 encoded=bool(stream.get('recordingUrl'));stop=threading.Event()
 transport='mjpeg-copy' if encoded and stream['state'].get('recording',{}).get('codec')=='mjpeg' else 'h264' if encoded else 'mjpeg'
 state={'lock':threading.Lock(),'frames':0,'targetFps':stream['state'].get('targetFps') or stream['state']['fps'],'response':None,'error':'','transport':transport}
 process=subprocess.Popen(_native_ffmpeg_command(stream,temp),stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE if encoded else subprocess.DEVNULL)
 if encoded:thread=threading.Thread(target=_encoded_stream_monitor,args=(process,stop,state),daemon=True,name='dvr-h264-copy-progress')
 else:thread=threading.Thread(target=_native_stream_pump,args=(stream['url'],process,stop,state),daemon=True,name='dvr-mjpeg-pump')
 thread.start();return process,stop,thread,state

def _native_stream_reader(url,stop,state):
 """Receive multipart MJPEG without letting transport jitter pace the output."""
 while not stop.is_set():
  response=None
  try:
   request=urllib.request.Request(url,headers={'User-Agent':'T-Camera-DVR/1','Cache-Control':'no-cache'})
   response=urllib.request.urlopen(request,timeout=2)
   if not response.headers.get_content_type().startswith('multipart/'):raise OSError('Native camera stream is not multipart MJPEG')
   with state['lock']:state['response']=response;state['error']=''
   buffer=bytearray()
   while not stop.is_set():
    chunk=response.read1(65536)
    if not chunk:break
    buffer.extend(chunk)
    while not stop.is_set():
     start=buffer.find(b'\xff\xd8')
     if start<0:
      if len(buffer)>1:del buffer[:-1]
      break
     if start:del buffer[:start]
     end=buffer.find(b'\xff\xd9',2)
     if end<0:
      if len(buffer)>16*1024*1024:raise OSError('Native camera frame exceeded 16 MB')
      break
     frame=bytes(buffer[:end+2]);del buffer[:end+2]
     if len(frame)<100:continue
     with state['lock']:
      state['frames']+=1;state['frameSequence']=state['frames'];state['latestFrame']=frame;state['lastFrameAt']=time.monotonic()
      if state.get('frameReady'):state['frameReady'].set()
  except (BrokenPipeError,ConnectionResetError):return
  except (OSError,ValueError,urllib.error.URLError) as error:
   with state['lock']:state['error']=str(error)[:160]
  finally:
   if response is not None:
    try:response.close()
    except OSError:pass
   with state['lock']:
    if state.get('response') is response:state['response']=None
  if not stop.wait(.25):continue
def _native_stream_pump(url,process,stop,state,target_fps=None):
 """Sample the newest camera frame on a fixed clock before feeding FFmpeg."""
 fps=float(target_fps or state.get('targetFps') or 30);interval=1.0/max(1.0,fps)
 ready=threading.Event()
 with state['lock']:state['frameReady']=ready
 reader=threading.Thread(target=_native_stream_reader,args=(url,stop,state),daemon=True,name='dvr-mjpeg-receiver')
 reader.start();next_frame_at=None;previous_sequence=None
 try:
  while not stop.is_set():
   with state['lock']:frame=state.get('latestFrame')
   if frame is None:
    if stop.wait(.01):break
    continue
   if next_frame_at is None:next_frame_at=time.monotonic()
   delay=next_frame_at-time.monotonic()
   if delay>0 and stop.wait(delay):break
   with state['lock']:
    frame=state.get('latestFrame');sequence=state.get('frameSequence',state.get('frames',0));last_frame_at=state.get('lastFrameAt',0)
   # Camera delivery and output ticks are independent clocks. Give a fresh
   # exposure a small bounded jitter window instead of re-encoding the previous
   # frame just before the next one arrives (which aliases two 30-Hz clocks).
   fresh_deadline=next_frame_at+interval*.5
   while frame is not None and sequence==previous_sequence and not stop.is_set() and time.monotonic()<fresh_deadline:
    with state['lock']:
     if state.get('frameSequence',state.get('frames',0))==previous_sequence:ready.clear()
    ready.wait(min(.002,max(0,fresh_deadline-time.monotonic())))
    with state['lock']:
     frame=state.get('latestFrame');sequence=state.get('frameSequence',state.get('frames',0));last_frame_at=state.get('lastFrameAt',0)
   if stop.is_set():break
   if frame is None:continue
   if last_frame_at and time.monotonic()-last_frame_at>2:
    raise OSError('Native camera source stalled: no fresh frame for more than two seconds')
   output_started=time.monotonic()
   process.stdin.write(frame);process.stdin.flush()
   with state['lock']:
    state['outputFrames']=state.get('outputFrames',0)+1
    fresh=sequence!=previous_sequence
    state['freshOutputFrames']=state.get('freshOutputFrames',0)+int(fresh)
    state['repeatedOutputFrames']=state.get('repeatedOutputFrames',0)+int(not fresh)
    state['droppedSourceFrames']=state.get('droppedSourceFrames',0)+(max(0,sequence-previous_sequence-1) if previous_sequence is not None else 0)
    state.setdefault('firstOutputMonotonic',output_started);state['lastOutputMonotonic']=output_started
    if not state.get('firstOutputEpoch'):state['firstOutputEpoch']=time.time()
   previous_sequence=sequence
   # Do not emit catch-up bursts when a pipe write or encoder stalls. The
   # image2pipe demuxer timestamps frames using wall clock, and the CFR filter
   # fills any gaps without shortening the captured event's playback timeline.
   next_frame_at=max(next_frame_at+interval,time.monotonic())
 except (BrokenPipeError,ConnectionResetError) as error:
  with state['lock']:state['error']=str(error)[:160]
 except OSError as error:
  with state['lock']:state['error']=str(error)[:160]
 finally:
  with state['lock']:response=state.get('response')
  if response is not None:
   try:response.close()
   except OSError:pass
  reader.join(timeout=3)
def _still_frame_reader(url,stop,state):
 """Fetch stills independently so network latency cannot compress video time."""
 while not stop.is_set():
  response=None
  try:
   request=urllib.request.Request(url,headers={'User-Agent':'T-Camera-DVR/1','Cache-Control':'no-cache'})
   response=urllib.request.urlopen(request,timeout=2)
   with state['lock']:state['response']=response
   if response.headers.get_content_type()!='image/jpeg':raise OSError('Camera did not return JPEG')
   body=response.read(16*1024*1024+1)
   if not 1024<=len(body)<=16*1024*1024 or body[:2]!=b'\xff\xd8' or body[-2:]!=b'\xff\xd9':raise OSError('Camera frame was incomplete')
   with state['lock']:
    state['frames']=state.get('frames',0)+1;state['latestFrame']=body;state['lastFrameAt']=time.monotonic();state['error']=''
  except (OSError,ValueError,urllib.error.URLError) as error:
   with state['lock']:state['error']=str(error)[:160]
  finally:
   if response is not None:
    try:response.close()
    except OSError:pass
   with state['lock']:
    if state.get('response') is response:state['response']=None
  if not stop.wait(.25):continue
def _still_stream_pump(url,process,stop,state,target_fps=2):
 """Record a steady 2-FPS still-camera fallback, repeating the latest image as needed."""
 interval=1.0/max(1.0,float(target_fps));reader=threading.Thread(target=_still_frame_reader,args=(url,stop,state),daemon=True,name='dvr-still-frame-receiver');reader.start();next_frame_at=None
 try:
  while not stop.is_set():
   with state['lock']:frame=state.get('latestFrame')
   if frame is None:
    if stop.wait(.02):break
    continue
   if next_frame_at is None:next_frame_at=time.monotonic()
   delay=next_frame_at-time.monotonic()
   if delay>0 and stop.wait(delay):break
   with state['lock']:frame=state.get('latestFrame')
   if frame is None:continue
   process.stdin.write(frame);process.stdin.flush()
   with state['lock']:
    state['outputFrames']=state.get('outputFrames',0)+1
    if not state.get('firstOutputEpoch'):state['firstOutputEpoch']=time.time()
   next_frame_at+=interval
 except (BrokenPipeError,ConnectionResetError) as error:
  with state['lock']:state['error']=str(error)[:160]
 except OSError as error:
  with state['lock']:state['error']=str(error)[:160]
 finally:
  with state['lock']:response=state.get('response')
  if response is not None:
   try:response.close()
   except OSError:pass
  reader.join(timeout=3)
def wait_for_capture_frame(process,state,timeout=8):
 deadline=time.monotonic()+timeout
 while time.monotonic()<deadline:
  with state['lock']:started=state.get('firstOutputEpoch')
  if started:return float(started)
  if process.poll() is not None:raise OSError('Video encoder stopped before the first frame')
  time.sleep(.02)
 raise OSError('Camera produced no recordable frame before the capture timeout')
def motion_video_required_frames(capture_started,deadline,target_fps):
 return math.ceil(max(0.0,float(deadline)-float(capture_started))*float(target_fps))
def motion_video_window_complete(now,deadline,capture_started,output_frames,target_fps):
 # output_frames counts JPEGs handed to ffmpeg, not finalized CFR packets. It
 # must not extend a selected wall-clock recording window when the encoder is
 # back-pressured; the finalized file is checked against the requested cadence.
 return float(now)>=float(deadline)
def _recorded_video_timing(path):
 try:
  result=subprocess.run([shutil.which('ffprobe') or 'ffprobe','-v','error','-count_packets','-select_streams','v:0','-show_entries','stream=avg_frame_rate,nb_read_packets','-show_entries','format=duration','-of','json',str(path)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=30)
  if result.returncode!=0:return None
  data=json.loads(result.stdout);stream=data['streams'][0];duration=float(data['format']['duration']);rate=stream.get('avg_frame_rate','0/0').split('/')
  fps=float(rate[0])/float(rate[1]) if len(rate)==2 and float(rate[1]) else 0.0
  frames=int(stream.get('nb_read_packets',0))
  return {'duration':duration,'fps':fps,'frames':frames}
 except (OSError,subprocess.SubprocessError,ValueError,KeyError,IndexError,TypeError,ZeroDivisionError):return None
def _recorded_video_matches(path,expected_duration,target_fps):
 timing=_recorded_video_timing(path)
 if not timing:return False
 expected=max(0.0,float(expected_duration));fps=max(1.0,float(target_fps))
 if timing['duration']+max(.5,2.0/fps)<expected:return False
 if abs(timing['fps']-fps)>max(.5,fps*.01):return False
 return timing['frames']>=math.floor(expected*fps*.97)
def finish_native_stream(process,temp,final,stop,thread,state,expected_duration=None,target_fps=None):
 stop.set()
 if state.get('transport') in ('h264','mjpeg-copy') and process.stdin:
  # FFmpeg owns the HTTP input. Its normal quit command closes just this
  # recording connection and finalizes the container, not the camera service.
  try:process.stdin.write(b'q\n');process.stdin.flush()
  except (OSError,ValueError):pass
 with state['lock']:response=state.get('response')
 if response is not None:
  try:response.close()
  except OSError:pass
 thread.join(timeout=3)
 return finish_video(process,temp,final,expected_duration,target_fps)
def abort_native_stream(process,temp,stop,thread,state):
 """Stop a failed capture without promoting its partial output to the library."""
 stop.set()
 with state['lock']:response=state.get('response')
 if response is not None:
  try:response.close()
  except OSError:pass
 thread.join(timeout=3)
 try:
  if process.stdin:process.stdin.close()
  process.wait(timeout=5)
 except Exception:
  try:process.terminate();process.wait(timeout=3)
  except Exception:
   try:process.kill();process.wait(timeout=2)
   except Exception:pass
def extend_motion_video_deadline(camera,epoch,duration=None,capture_started=False,monotonic_epoch=None):
 """Reserve the full selected duration from first captured frame, not setup time."""
 with RECORDING_LOCK:
  policy=RECORDING_POLICY[camera];state=RECORDING_STATE[camera]
  seconds=int(duration if duration is not None else policy['motionVideoSeconds'])
  proposed=float(epoch)+seconds;proposed_monotonic=float(monotonic_epoch if monotonic_epoch is not None else time.monotonic())+seconds
  deadline=max(float(state.get('motionVideoUntil',0) or 0),proposed)
  deadline_monotonic=max(float(state.get('motionVideoDeadlineMonotonic',0) or 0),proposed_monotonic)
  state.update(motionVideoUntil=deadline,motionVideoDeadlineEpoch=deadline,motionVideoDeadlineMonotonic=deadline_monotonic,motionVideoRequestedSeconds=seconds)
  if capture_started:state['motionVideoCaptureStartedEpoch']=float(epoch)
  else:state['motionVideoTriggeredEpoch']=float(epoch)
  return deadline
def _discovery_grace_pages(registry,responding,now):
 """Keep a recently seen host through at most two missed scans / three minutes.

 A responsive host that reports a camera unplugged is NOT a network miss.
 Retained cards are explicitly disconnected and cannot issue camera actions.
 """
 kept={}
 responding_origins={_http_origin(node.get('url')) for node in responding.values()} if isinstance(responding,dict) else set()
 for page_id,old in registry.items():
  if (not isinstance(old,dict) or old.get('node') in responding
      or _http_origin(old.get('url')) in responding_origins):continue
  try:
   age=max(0,now-float(old.get('lastSeenEpoch',0)));misses=int(old.get('missedScans',0))+1
  except (TypeError,ValueError,OverflowError):continue
  if age>180 or misses>=3:continue
  kept[page_id]={**old,'connected':False,'nodeReachable':False,'reconnecting':True,
                 'missedScans':misses,'error':'Host check missed; reconnecting to the same camera'}
 return kept

def _scan_camera_pages(force=True):
 configured=_configured_discovery_nodes()
 known_nodes=dict(DISCOVERED_NODE_CACHE)
 for page in _camera_page_snapshot():
  if time.time()-float(page.get('lastSeenEpoch',0) or 0)<180:
   known_nodes.setdefault(page['node'],{'id':page['node'],'label':page.get('nodeLabel',page['node']),'url':page['url']})
 known_by_origin={}
 for node in known_nodes.values():
  for url in node_candidate_urls(node):
   origin=_http_origin(url);fallback='device-'+hashlib.sha256(('url:'+origin.rstrip('/').lower()).encode()).hexdigest()[:12]
   # Prefer an earlier authoritative device identity over a transient URL-only
   # alias left by an older scan. An optional metadata timeout is not a new host.
   if origin and (origin not in known_by_origin or node['id']!=fallback):known_by_origin[origin]=node
 known_hosts={urllib.parse.urlsplit(url).hostname for node in list(configured.values())+list(known_nodes.values()) for url in node_candidate_urls(node)}
 nodes=_default_discovery_nodes()
 nodes.update(configured)
 for host in _local_camera_subnet_hosts():
  node_id='host-'+hashlib.sha256(host.encode()).hexdigest()[:12]
  if node_id not in nodes:nodes[node_id]={'id':node_id,'label':'Camera host Â· '+host,'url':'http://'+host,'host':host}
 probes={}
 def inspect(node_id,node):
  try:
   # Let the HTTP connection itself perform neighbor discovery. A separate
   # sub-second TCP preflight can time out during cold ARP resolution on Wi-Fi
   # and incorrectly hide a healthy camera host from the first scan.
   capabilities={}
   try:_,capabilities=node_request_json(node,'/hub/capabilities',timeout=1.5)
   except Exception:pass # Older camera hosts expose identity in /cameras instead.
   # A hot/low-power host may need several seconds for its hardware inventory.
   # Its API's own short cache still refreshes unplug changes; forcing several
   # simultaneous address probes to rescan hardware only adds contention.
   known=node_id=='local' or urllib.parse.urlsplit(node['url']).hostname in known_hosts
   active,catalog=node_request_json(node,'/cameras?rescan=0',timeout=6.0 if known else 2.0)
   if not isinstance(catalog,dict) or not isinstance(catalog.get('cameras'),list):return
   native_video=None
   try:
    _,video_state=node_request_json(node,'/controls/video-state',timeout=1.0)
    native_video=_valid_native_stream_state(video_state)
   except Exception:pass
   motion_capabilities={}
   try:
    _,motion_state=node_request_json(node,'/controls/capabilities',timeout=1.5)
    motion_capabilities=motion_state.get('cameraCapabilities',{}) if isinstance(motion_state,dict) else {}
    if not isinstance(motion_capabilities,dict):motion_capabilities={}
   except Exception:pass
   # Identify a physical host, not each of its Ethernet/Wi-Fi addresses.
   # Prefer a host-generated opaque device ID; older Pi hubs have a stable
   # nodeId/hostname, while the IP URL is only the final compatibility fallback.
   identity=(capabilities.get('deviceId') or catalog.get('deviceId') or
             capabilities.get('nodeId') or catalog.get('nodeId') or
             capabilities.get('hostname') or catalog.get('hostname'))
   prior=known_by_origin.get(_http_origin(active))
   stable_node_id=prior['id'] if not identity and prior else ''
   if not identity:identity='url:'+active.rstrip('/').lower()
   label=(capabilities.get('displayName') or capabilities.get('hostname') or capabilities.get('nodeId') or
          catalog.get('hostname') or catalog.get('nodeId') or (prior or {}).get('label') or node.get('label') or 'Camera host')
   public=_browser_camera_base(node,active,capabilities)
   probes[node_id]={'ok':True,'identity':str(identity).strip().lower(),
                    'catalog':catalog,'url':public,'activeUrl':active,
                     'label':str(label)[:96],'node':node,'nativeVideo':native_video,
                     'motionCapabilities':motion_capabilities,'stableNodeId':stable_node_id}
  except Exception:return
 with concurrent.futures.ThreadPoolExecutor(max_workers=48,thread_name_prefix='camera-host-scan') as pool:
  futures=[pool.submit(inspect,node_id,node) for node_id,node in nodes.items()]
  concurrent.futures.wait(futures,timeout=3.2)
 # Merge all successful addresses by physical identity. A multi-homed Pi is
 # one host with alternate URLs, not two camera devices. Camera IDs remain
 # scoped to that host, so identical webcam models on different Pis stay apart.
 results={};local_identity=(probes.get('local') or {}).get('identity','')
 for source_id,result in probes.items():
  if not result.get('ok'):continue
  identity=result['identity']
  node_id='local' if source_id=='local' or (local_identity and identity==local_identity) else result.get('stableNodeId') or 'device-'+hashlib.sha256(identity.encode()).hexdigest()[:12]
  source=result['node'];existing=results.get(node_id)
  source_url=result['activeUrl'].rstrip('/')
  if existing:
   merged=existing['node'];alternates=list(merged.get('alternateUrls',[]))
   for candidate in (source_url,source.get('url','').rstrip('/'),*source.get('alternateUrls',[])):
    if candidate and candidate!=merged['url'] and candidate not in alternates:alternates.append(candidate)
   merged['alternateUrls']=alternates
   # Prefer a configured/displayable primary URL, but retain every responsive
   # interface so a browser can fail over if one link disappears.
   if not merged.get('backendUrl') and source.get('backendUrl'):
    merged['url']=source['url'];merged['backendUrl']=source['backendUrl']
   continue
  canonical={'id':node_id,'label':LOCAL_CAMERA_HOST_LABEL if node_id=='local' else str(result['label']),
             'url':source.get('url',source_url),'host':source.get('host','')}
  if source.get('backendUrl'):canonical['backendUrl']=source['backendUrl']
  if source.get('alternateUrls'):canonical['alternateUrls']=list(source['alternateUrls'])
  if source_url!=canonical['url'].rstrip('/'):
   canonical.setdefault('alternateUrls',[]).append(source_url)
  result['node']=canonical;results[node_id]=result
 if not results:
  raise OSError('No camera-host APIs responded; retaining the last-known camera inventory')
 # Publish only hosts that answered the camera-host API. This prevents the
 # overview and skeleton from manufacturing device cards for absent machines.
 nodes={node_id:result['node'] for node_id,result in results.items()}
 previous_nodes=dict(DISCOVERED_NODE_CACHE)
 with DISCOVERY_LOCK:
  try:registry=json.loads(CAMERA_PAGE_REGISTRY.read_text())
  except (OSError,ValueError,TypeError):registry={}
  if not isinstance(registry,dict):registry={}
  grace=_discovery_grace_pages(registry,nodes,time.time())
  previous_pages={key:dict(page) for key,page in registry.items() if isinstance(page,dict)}
  for page in registry.values():
   page['connected']=False;page['selected']=False;page['nodeReachable']=False
  now=time.time();live=set()
  for node_id,node in nodes.items():
   result=results.get(node_id,{'ok':False,'error':'Discovery timed out'})
   if result.get('ok'):
    catalog=result['catalog'];selected=(catalog.get('selected') or {}).get('id','')
    for camera in catalog.get('cameras',[]):
     camera_id=str(camera.get('id',''))
     if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}',camera_id):continue
     page_id=node_id+':'+camera_id;live.add(page_id)
     selected_camera=camera_id==selected
     recorder_id=_recorder_id_for_node(node) if selected_camera and not camera.get('previewOnly') else ''
     manual_recorder_id=_recorder_id_for_node(node) if not camera.get('previewOnly') and result.get('nativeVideo') else ''
     page={'id':page_id,'node':node_id,'archiveCameraId':archive_camera_id(node_id,camera_id),'nodeLabel':node.get('label',node_id),'url':result.get('url',node['url'].rstrip('/')),'cameraId':camera_id,'label':str(camera.get('label') or camera.get('model') or 'Detected camera')[:120],'backend':str(camera.get('backend',''))[:24],'kind':str(camera.get('kind',''))[:40],'model':str(camera.get('model',''))[:80],'capture':camera.get('capture',{}),'previewOnly':camera.get('previewOnly') is True,'recorderId':recorder_id,'manualRecorderId':manual_recorder_id,'connected':True,'selected':selected_camera,'firstSeenEpoch':registry.get(page_id,{}).get('firstSeenEpoch',now),'lastSeenEpoch':now}
     motion=result.get('motionCapabilities',{}).get(camera_id,{})
     if isinstance(motion,dict) and motion.get('panTilt') is True:page['capabilities']={'panTilt':True}
     previous=previous_pages.get(page_id,{})
     if selected_camera and previous.get('selected') and not result.get('nativeVideo'):
      for field in ('liveStreamUrl','liveVideoUrl','liveVideoCodec','liveSourceFps'):
       if field in previous:page[field]=previous[field]
     if selected_camera and not camera.get('previewOnly') and result.get('nativeVideo'):
      page['liveStreamUrl']=result['url'].rstrip('/')+'/controls/stream.mjpg'
      page['liveSourceFps']=result['nativeVideo']['fps']
      preview=result['nativeVideo'].get('livePreview') or {}
      if preview.get('version')==1:
       page['liveVideoUrl']=result['url'].rstrip('/')+'/controls/live.mp4'
       page['liveVideoCodec']='h264'
      elif preview.get('version')==2 and recorder_id=='pi4' and node_id=='local' and os.environ.get('CCC_PREVIEW_CAMERA_ID') and camera_id==os.environ['CCC_PREVIEW_CAMERA_ID']:
       page['liveH264Url']=result['url'].rstrip('/')+'/controls/live.h264'
       page['liveH264Generation']=result['nativeVideo']['captureGeneration']
       page['liveVideoCodec']='h264';page['liveVideoVersion']=2
     page.update(_preview_only_live_fields(camera,result['url']))
     registry[page_id]=page
   for page in registry.values():
    if page.get('node')==node_id and page.get('id') not in live:
     page['connected']=False;page['selected']=False;page['nodeReachable']=True
     catalog=result.get('catalog') or {};worker=catalog.get('worker') or {}
     page['error']=str(catalog.get('detectionHint') or worker.get('error') or 'Camera was not returned by the latest hardware scan')[:180]
  # The inventory is an active snapshot, not an address book. Unplugged or
  # unreachable hardware must disappear instead of lingering as a hidden page.
  registry={page_id:page for page_id,page in registry.items() if page.get('connected')}
  # Do not retain a URL-only alias beside the same camera on a responding host.
  live_keys={(_http_origin(page.get('url')),page.get('cameraId')) for page in registry.values()}
  grace={key:page for key,page in grace.items() if (_http_origin(page.get('url')),page.get('cameraId')) not in live_keys}
  registry.update(grace)
  for page in grace.values():
   node_id=page['node']
   nodes.setdefault(node_id,previous_nodes.get(node_id) or {'id':node_id,'label':page.get('nodeLabel',node_id),'url':page['url']})
  DISCOVERED_NODE_CACHE.clear();DISCOVERED_NODE_CACHE.update(nodes)
  temporary=CAMERA_PAGE_REGISTRY.with_suffix('.tmp');temporary.write_text(json.dumps(registry,separators=(',',':'))+'\n');os.chmod(temporary,0o640);os.replace(temporary,CAMERA_PAGE_REGISTRY)
  pages=sorted(registry.values(),key=lambda page:(not page.get('connected',False),page.get('nodeLabel',''),page.get('label','')))
 return {'pages':pages,'nodes':[{'id':node_id,'label':node.get('label',node_id),'url':results.get(node_id,{}).get('url',node['url']),'alternateUrls':list(node.get('alternateUrls',[])),'reachable':node_id in results,'reconnecting':node_id not in results,'error':'' if node_id in results else 'Host check missed; retaining recent camera'} for node_id,node in nodes.items()],'template':'Detected camera controls','refreshedEpoch':time.time()}
def _camera_discovery_worker():
 try:
  result=_scan_camera_pages(force=True)
  error=''
  nodes=result.get('nodes',[])
 except Exception as exc:
  error=str(exc)[:180];nodes=[]
 with DISCOVERY_SCAN_LOCK:
  DISCOVERY_SCAN_STATE.update(running=False,completedEpoch=time.time(),error=error,nodes=nodes)
def _camera_page_snapshot():
 try:registry=json.loads(CAMERA_PAGE_REGISTRY.read_text())
 except (OSError,ValueError,TypeError):registry={}
 if not isinstance(registry,dict):registry={}
 pages=sorted(registry.values(),key=lambda page:(not page.get('connected',False),page.get('nodeLabel',''),page.get('label','')))
 return pages
def camera_pages(force=False):
 now=time.time()
 with DISCOVERY_SCAN_LOCK:
  stale=now-float(DISCOVERY_SCAN_STATE.get('completedEpoch',0) or 0)>=DISCOVERY_INTERVAL_SECONDS
  if (force or stale) and not DISCOVERY_SCAN_STATE.get('running'):
   DISCOVERY_SCAN_STATE.update(running=True,startedEpoch=now,error='')
   threading.Thread(target=_camera_discovery_worker,daemon=True,name='camera-discovery-scan').start()
  scan_state=dict(DISCOVERY_SCAN_STATE)
  # Serve the last-known inventory immediately while refresh runs in the
  # background. The caller can render it at once and reconcile only after a
  # successful scan; an error must never erase a previously useful snapshot.
  pages=_camera_page_snapshot()
  nodes=scan_state.get('nodes') or []
  if not nodes and pages:
   cached_nodes={}
   for page in pages:
    node_id=str(page.get('node',''))
    if not node_id:continue
    cached_nodes.setdefault(node_id,{'id':node_id,'label':str(page.get('nodeLabel') or node_id),'url':str(page.get('url') or ''),'alternateUrls':[],'reachable':True,'lastKnown':True,'error':''})
   nodes=list(cached_nodes.values())
  if not nodes and scan_state.get('running'):
   nodes=[{'id':'scan','label':'Local network scan','url':'','reachable':None,'error':'Searching for camera hosts'}]
  cache_epoch=max((float(page.get('lastSeenEpoch',0) or 0) for page in pages),default=0)
  cache_age=max(0,int(now-cache_epoch)) if cache_epoch else None
  return {'pages':pages,'nodes':nodes,'scan':scan_state,'cache':{'lastKnown':bool(pages and (scan_state.get('running') or scan_state.get('error'))),'ageSeconds':cache_age},'template':'Detected camera controls','refreshedEpoch':scan_state.get('completedEpoch',0)}

def camera_discovery_loop():
 # Independent of browsers: discover plug/unplug changes on a steady cadence.
 # camera_pages only starts a worker when the cached scan is stale, so this
 # lightweight loop never blocks the HTTP server or duplicates an active scan.
 while True:
  try:camera_pages(force=False)
  except Exception:pass
  time.sleep(5)
def select_camera_page(node_id,camera_id):
 node=discovery_nodes().get(node_id)
 if not node or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}',str(camera_id)):raise ValueError('Unknown camera page')
 recorder=_recorder_id_for_node(node)
 if recorder:
  with RECORDING_LOCK:state=dict(RECORDING_STATE.get(recorder,{}))
  selected=next((item for item in _camera_page_snapshot() if item.get('node')==node_id and item.get('selected') is True),None)
  if state.get('manualVideo') and state.get('manualVideoCameraId')!=camera_id:
   raise ValueError('Stop the active manual recording before switching cameras on this host')
  if (state.get('continuousVideo') or state.get('motionVideoState')=='recording Â· native stream') and selected and selected.get('cameraId')!=camera_id:
   raise ValueError('Stop the active DVR stream before switching cameras on this host')
 body=json.dumps({'id':camera_id}).encode();last=None
 for base in node_candidate_urls(node):
  try:
   request=urllib.request.Request(base+'/cameras/select',data=body,headers={'Content-Type':'application/json'},method='POST')
   with urllib.request.urlopen(request,timeout=15) as response:
    if response.status!=200:raise OSError('Camera selection failed')
    selected=json.loads(response.read(5*1024*1024))
   return {'ok':True,'selected':selected,'pages':camera_pages(force=True)['pages']}
  except Exception as error:last=error
 raise last or OSError('Camera selection failed')
def capture_camera_photo(node_id,camera_id):
 node,page=_camera_control_target(node_id,camera_id)
 with CAMERA_ACTION_LOCKS_GUARD:action_lock=CAMERA_ACTION_LOCKS.setdefault(node_id,threading.Lock())
 with action_lock:
  node,page=_camera_control_target(node_id,camera_id)
  previous=next((item for item in _camera_page_snapshot() if item.get('node')==node_id and item.get('selected') is True),None)
  base=_http_origin(page.get('url')) or (node_candidate_urls(node) or [''])[0]
  if not base:raise OSError('Camera host URL is unavailable')
  preview_only=page.get('previewOnly') is True
  selected_here=page.get('selected') is True
  try:
   if not selected_here and not preview_only:
    select_camera_page(node_id,camera_id)
   page=dict(page,orientation=capture_orientation(node_id,camera_id))
   payload=json.dumps({'cameraId':camera_id}).encode()
   request=urllib.request.Request(base+'/monitor/capture-photo',data=payload,
       headers={'Content-Type':'application/json','Origin':base},method='POST')
   try:
    with urllib.request.urlopen(request,timeout=20) as response:
     content_type=response.headers.get_content_type()
     body=response.read(16*1024*1024+1)
     if response.status!=200:raise OSError('Camera photo capture failed')
    if content_type!='image/jpeg' or len(body)>16*1024*1024 or body[:2]!=b'\xff\xd8' or body[-2:]!=b'\xff\xd9':
     raise OSError('Camera did not return a complete original JPEG')
    archive_camera=page.get('archiveCameraId') or archive_camera_id(node_id,camera_id)
    stamp,storage_key=write_manual_dvr_photo(archive_camera,page,body)
    return {'ok':True,'cameraId':camera_id,'node':node_id,'archiveCameraId':archive_camera,
            'capturedEpoch':stamp,'storageKey':storage_key}
   except urllib.error.HTTPError as error:
    if error.code not in (404,405,502) or preview_only:raise
    # Older hubs proxy unknown routes to their retired event-camera backend,
    # returning 502 instead of 404. Use their existing DVR still source only
    # after independently confirming the exact selected physical camera.
    recorder=_recorder_id_for_node(node)
    still_url=recorder_catalog().get(recorder,{}).get('stillUrl')
    if still_url:
     live_catalog=request_json(base+'/cameras',timeout=5)
     if (live_catalog.get('selected') or {}).get('id')!=camera_id:
      raise OSError('Selected camera changed; photo was not saved')
     body=fetch_jpeg(still_url)
     archive_camera=page.get('archiveCameraId') or archive_camera_id(node_id,camera_id)
     stamp,storage_key=write_manual_dvr_photo(archive_camera,page,body)
     return {'ok':True,'cameraId':camera_id,'node':node_id,'archiveCameraId':archive_camera,
             'capturedEpoch':stamp,'storageKey':storage_key}
    # Older non-CM5 hubs expose only event-ring capture. It is safe only after
    # selecting this exact physical camera; preview-only devices never fall
    # back to the unrelated host-default event camera.
    request=urllib.request.Request(base+'/capture?format=json',data=b'',headers={'Content-Length':'0'},method='POST')
    with urllib.request.urlopen(request,timeout=20) as response:
     body=response.read(65536)
     if response.status!=200:raise OSError('Camera photo capture failed')
   try:result=json.loads(body)
   except (ValueError,UnicodeError):
    text=body.decode('utf-8','replace').strip()
    result={'eventId':int(text)} if text.isdigit() else {}
   if not isinstance(result,dict) or not result.get('eventId'):
    raise OSError('Camera did not confirm that the photo was saved')
   return {'ok':True,'cameraId':camera_id,'node':node_id,'eventId':result.get('eventId'),
           'archiveId':result.get('archiveId'),'storageKey':result.get('key') or result.get('storageKey')}
  finally:
   if not selected_here and not preview_only and previous and previous.get('cameraId') and previous.get('cameraId')!=camera_id:
    try:
     payload=json.dumps({'id':previous['cameraId']}).encode()
     request=urllib.request.Request(base+'/cameras/select',data=payload,headers={'Content-Type':'application/json'},method='POST')
     with urllib.request.urlopen(request,timeout=8) as response:response.read(65536)
    except Exception:pass
def write_manual_dvr_photo(camera,item,body):
 if not re.fullmatch(r'[a-z0-9_-]{1,40}',str(camera)):
  raise ValueError('Invalid camera archive identity')
 if not isinstance(body,(bytes,bytearray)) or not 1024<=len(body)<=16*1024*1024:
  raise ValueError('Camera returned an invalid or oversized JPEG')
 try:
  with Image.open(io.BytesIO(body)) as image:
   if image.format!='JPEG':raise ValueError('Camera photo is not a JPEG')
   image.verify()
 except (OSError,ValueError) as error:raise ValueError('Camera returned an invalid JPEG') from error
 space=_capture_space_available(CFG['photos'])
 if space is not True:raise OSError(space[1])
 root=Path(CFG['photos']);root.mkdir(parents=True,exist_ok=True)
 stem=still_name(camera)+'-'+str(uuid.uuid4().int%1_000_000).zfill(6)
 image=root/(stem+'.jpg');metadata=root/(stem+'.json')
 image_tmp=root/('.'+stem+'.jpg.partial');meta_tmp=root/('.'+stem+'.json.partial')
 stamp=time.time()
 payload={'source':'dvr-manual-photo','cameraId':camera,'cameraLabel':str(item.get('label') or camera)[:120],
          'cameraNode':str(item.get('nodeLabel') or item.get('node') or '')[:96],
          'hardwareCameraId':str(item.get('cameraId') or '')[:96],
          'cameraBackend':str(item.get('backend') or '')[:24],'epoch':stamp,'jpegBytes':len(body),
          'trigger':'manual-camera-capture','storageKey':stem,'originalUnmodified':True}
 payload['orientation']=item.get('orientation')
 try:
  with image_tmp.open('xb') as stream:
   stream.write(body);stream.flush();os.fsync(stream.fileno())
  with meta_tmp.open('x',encoding='utf-8') as stream:
   json.dump(payload,stream,separators=(',',':'));stream.flush();os.fsync(stream.fileno())
  os.replace(image_tmp,image);os.replace(meta_tmp,metadata)
  _fsync_directory(root)
  os.utime(image,(stamp,stamp));os.utime(metadata,(stamp,stamp))
  return stamp,stem
 except Exception:
  image_tmp.unlink(missing_ok=True);meta_tmp.unlink(missing_ok=True)
  image.unlink(missing_ok=True);metadata.unlink(missing_ok=True)
  raise
def camera_view_settings(node_id,camera_id,patch=None):
 node=discovery_nodes().get(node_id)
 if not node or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}',str(camera_id)):raise ValueError('Unknown camera template')
 base=None
 if patch is None:return node_request_json(node,'/view/settings?camera='+urllib.parse.quote(camera_id,safe=''))[1]
 for candidate in node_candidate_urls(node):
  try:
   request_json(candidate+'/status')
   base=candidate;break
  except Exception:pass
 if base is None:base=node_candidate_urls(node)[0]
 allowed={key:patch[key] for key in ('cameraRotation','mirrorHorizontal','mirrorVertical','fitMode') if key in patch};allowed['cameraId']=camera_id
 rotation=allowed.get('cameraRotation',0)
 if type(rotation) not in (int,float) or not -359<=rotation<=359:raise ValueError('Rotation must be between -359 and 359 degrees')
 if 'mirrorHorizontal' in allowed and type(allowed['mirrorHorizontal']) is not bool:raise ValueError('Invalid horizontal flip')
 if 'mirrorVertical' in allowed and type(allowed['mirrorVertical']) is not bool:raise ValueError('Invalid vertical flip')
 if allowed.get('fitMode','contain') not in ('contain','cover'):raise ValueError('Invalid frame fit')
 body=json.dumps(allowed).encode();request=urllib.request.Request(base+'/view/settings',data=body,headers={'Content-Type':'application/json'},method='POST')
 with urllib.request.urlopen(request,timeout=10) as response:result=json.loads(response.read(1024*1024))
 with ORIENTATION_CACHE_LOCK:ORIENTATION_CACHE.pop((node_id,camera_id),None)
 return result

def capture_orientation(node_id,camera_id):
 # Read by physical ID, never use the host's default/first camera profile.
 profile=media_orientation.normalize(camera_view_settings(node_id,camera_id),camera_id)
 return dict(profile,capturedEpoch=time.time(),basis='capture-time')

def recorder_orientation(camera,item):
 page=next((p for p in _camera_page_snapshot() if p.get('recorderId')==camera and p.get('connected') and p.get('selected')),None)
 if not page:raise OSError('Selected physical camera orientation is not available; capture will retry')
 node=discovery_nodes().get(page['node'])
 if not node:raise OSError('Camera host is unavailable; capture will retry')
 catalog=node_request_json(node,'/cameras')[1]
 if (catalog.get('selected') or {}).get('id')!=page['cameraId']:raise OSError('Selected physical camera changed; capture will retry after discovery')
 return capture_orientation(page['node'],page['cameraId'])

def write_video_orientation(final,orientation,camera):
 # Atomically finalized sidecar is archived with the immutable source video.
 path=final.with_suffix('.json');temp=path.with_suffix('.json.partial')
 payload={'source':'dvr-video','cameraId':camera,'hardwareCameraId':orientation['cameraId'],
          'orientation':orientation,'originalUnmodified':True}
 with temp.open('w',encoding='utf-8') as stream:
  json.dump(payload,stream,separators=(',',':'));stream.flush();os.fsync(stream.fileno())
 os.replace(temp,path);_fsync_directory(path.parent)
def normalized_policy(source):
 legacy_stills=bool(source.get('stills',False));legacy_mode=source.get('stillMode','motion')
 return {'continuousVideo':bool(source.get('continuousVideo',source.get('video',False))),'motionVideo':bool(source.get('motionVideo',False)),'intervalStills':bool(source.get('intervalStills',legacy_stills and legacy_mode in ('timed','both'))),'motionStills':bool(source.get('motionStills',legacy_stills and legacy_mode in ('motion','both'))),'stillIntervalSeconds':min(86400,max(1,int(source.get('stillIntervalSeconds',30)))),'motionThresholdPercent':min(80,max(2,float(source.get('motionThresholdPercent',12)))),'motionCooldownSeconds':min(3600,max(2,int(source.get('motionCooldownSeconds',10)))),'motionVideoSeconds':min(3600,max(5,int(source.get('motionVideoSeconds',30))))}
def load_recording_policy():
 global RECORDING_POLICY
 catalog=recorder_catalog();loaded={}
 try:
  source=json.loads(RECORDING_POLICY_FILE.read_text())
  if isinstance(source,dict):loaded=source
 except (OSError,ValueError,TypeError):pass
 with RECORDING_LOCK:
  RECORDING_POLICY={camera:normalized_policy(loaded.get(camera,{}) if isinstance(loaded.get(camera,{}),dict) else {}) for camera in catalog}
  for camera,item in catalog.items():
   policy=RECORDING_POLICY[camera]
   RECORDING_STATE[camera]={'camera':camera,'label':item.get('label',camera),**policy,'video':policy['continuousVideo'],'stills':policy['intervalStills'] or policy['motionStills'],'manualVideo':False,'manualVideoCameraId':'','manualVideoArchiveCameraId':'','manualVideoCameraLabel':'','manualVideoNode':'','manualVideoSegmentMinutes':3,'manualVideoState':'off','manualVideoSegmentsSaved':0,'videoState':'starting' if policy['continuousVideo'] else 'off','intervalStillState':'starting' if policy['intervalStills'] else 'off','motionStillState':'watching' if policy['motionStills'] else 'off','motionVideoState':'watching' if policy['motionVideo'] else 'off','motionVideoUntil':0.0,'motionVideoDeadlineMonotonic':0.0,'lastStillEpoch':None,'lastVideoEpoch':None,'error':''}
def save_recording_policy():
 temp=RECORDING_POLICY_FILE.with_suffix('.tmp')
 with RECORDING_LOCK:payload=json.dumps(RECORDING_POLICY,separators=(',',':'))+'\n'
 temp.write_text(payload);os.chmod(temp,0o640);os.replace(temp,RECORDING_POLICY_FILE)
def recording_status():
 with RECORDING_LOCK:
  cameras=[dict(RECORDING_STATE[camera]) for camera in recorder_catalog() if camera in RECORDING_STATE]
  for item in cameras:
   if item.get('bufferedVideoError'):item['error']=item['bufferedVideoError']
   if item.get('continuousVideo') and item.get('continuousHold'):
    item['error']=' '.join(filter(None,(item.get('error'),item['continuousHold'])))
   if item.get('bufferedMotionState'):item['motionVideoState']=item['bufferedMotionState']
   if item.get('motionVideo') or item.get('motionStills'):
    failure=item.get('lastMotionFailure') or {}
    if item.get('motionViewPaused'):
     item['error']='Motion zone paused. Return to its saved camera position or resave the zone for this view.'
    elif (not item.get('error') and item.get('motionVideo') and failure
          and failure['epoch']>(item.get('lastMotionVideoEpoch') or 0) and time.time()-failure['epoch']<60):
     item['error']='Last motion clip did not finish. Watching for new motion. '+failure['error']
  return {'cameras':cameras,'videoSegmentMinutes':5,'manualVideoSegmentMinutes':[1,2,3,4,5],'limits':{'stillIntervalSeconds':[1,86400],'motionVideoSeconds':[5,3600]},'storage':'DVR archive','note':'Recording modes are independent. Finalized videos are released from local spool only after the external archive is verified; event and analysis-pipeline images remain until processed or explicitly cleared. Capture pauses before the configured local free-space reserve is crossed.'}
def set_recording(camera,kind,enabled=None,settings=None):
 aliases={'video':'continuousVideo','stills':'motionStills'};kind=aliases.get(kind,kind)
 if camera not in recorder_catalog() or kind not in ('continuousVideo','motionVideo','intervalStills','motionStills') or not isinstance(enabled,bool):raise ValueError('Invalid recording request')
 with RECORDING_LOCK:
  RECORDING_POLICY[camera][kind]=enabled;RECORDING_STATE[camera][kind]=enabled
  if isinstance(settings,dict):
   interval=min(86400,max(1,int(settings.get('stillIntervalSeconds',RECORDING_POLICY[camera]['stillIntervalSeconds']))))
   threshold=min(80,max(2,float(settings.get('motionThresholdPercent',RECORDING_POLICY[camera]['motionThresholdPercent']))))
   cooldown=min(3600,max(2,int(settings.get('motionCooldownSeconds',RECORDING_POLICY[camera]['motionCooldownSeconds']))))
   duration=min(3600,max(5,int(settings.get('motionVideoSeconds',RECORDING_POLICY[camera]['motionVideoSeconds']))))
   RECORDING_POLICY[camera].update(stillIntervalSeconds=interval,motionThresholdPercent=threshold,motionCooldownSeconds=cooldown,motionVideoSeconds=duration)
   RECORDING_STATE[camera].update(stillIntervalSeconds=interval,motionThresholdPercent=threshold,motionCooldownSeconds=cooldown,motionVideoSeconds=duration)
  RECORDING_STATE[camera].update(video=RECORDING_POLICY[camera]['continuousVideo'],stills=RECORDING_POLICY[camera]['intervalStills'] or RECORDING_POLICY[camera]['motionStills'])
  state_key={'continuousVideo':'videoState','motionVideo':'motionVideoState','intervalStills':'intervalStillState','motionStills':'motionStillState'}[kind]
  RECORDING_STATE[camera][state_key]='starting' if enabled else 'stopping'
  if kind=='motionVideo':RECORDING_STATE[camera].pop('bufferedMotionState',None)
  RECORDING_STATE[camera]['error']=''
 save_recording_policy()
 if (recorder_catalog().get(camera,{}).get('remoteVideo') and kind in ('motionVideo','continuousVideo')
     and not _native_video_endpoint(camera,recorder_catalog()[camera])):
  remote_video_request(camera,{'motionVideo':RECORDING_POLICY[camera]['motionVideo'],'continuousVideo':RECORDING_POLICY[camera]['continuousVideo'],'seconds':RECORDING_POLICY[camera]['motionVideoSeconds'],'stop':not RECORDING_POLICY[camera]['motionVideo']})
 return recording_status()
def set_manual_recording(camera,action,segment_minutes=3):
 catalog=recorder_catalog()
 if camera not in catalog:raise ValueError('Manual DVR recording is not available for this camera')
 if action not in ('start','stop'):raise ValueError('Choose start or stop')
 with RECORDING_LOCK:
  state=RECORDING_STATE.get(camera)
  continuous=bool(RECORDING_POLICY.get(camera,{}).get('continuousVideo'))
  if state is None:raise ValueError('Recorder is not initialized for this camera')
  if action=='start':
   if continuous:raise ValueError('Continuous recording is already active for this camera')
   if state.get('manualVideo'):return recording_status()
   try:minutes=int(segment_minutes)
   except (TypeError,ValueError,OverflowError):raise ValueError('Segment length must be from 1 to 5 minutes')
   if minutes<1 or minutes>5:raise ValueError('Segment length must be from 1 to 5 minutes')
  else:minutes=int(state.get('manualVideoSegmentMinutes',3))
 if action=='start':
  if not _native_video_endpoint(camera,catalog[camera],force=True):
   raise ValueError('A native camera video stream is unavailable; manual recording was not started')
  with RECORDING_LOCK:
   state=RECORDING_STATE[camera]
   if RECORDING_POLICY[camera].get('continuousVideo'):raise ValueError('Continuous recording is already active for this camera')
   state.update(manualVideo=True,manualVideoSegmentMinutes=minutes,manualVideoState='starting',manualVideoSegmentsSaved=0,manualVideoStartedEpoch=time.time(),error='')
 else:
  with RECORDING_LOCK:
   state=RECORDING_STATE[camera]
   if not state.get('manualVideo'):return recording_status()
   state.update(manualVideo=False,manualVideoState='stopping')
 return recording_status()
def set_manual_camera_recording(node_id,camera_id,action,segment_minutes=3):
 """Record from the exact discovered camera, selecting its host input first."""
 if action not in ('start','stop'):raise ValueError('Choose start or stop')
 node,page=_camera_control_target(node_id,camera_id)
 if page.get('previewOnly') is True:raise ValueError('This camera exposes preview-only video and has no native recording stream')
 recorder=_recorder_id_for_node(node)
 catalog=recorder_catalog()
 if not recorder or recorder not in catalog:raise ValueError('This camera host has no configured native DVR recorder')
 with CAMERA_ACTION_LOCKS_GUARD:action_lock=CAMERA_ACTION_LOCKS.setdefault(node_id,threading.Lock())
 with action_lock:
  with RECORDING_LOCK:
   state=RECORDING_STATE.get(recorder)
   if state is None:raise ValueError('Native DVR recorder is not ready for this camera host')
   if action=='start' and state.get('manualVideo'):
    if state.get('manualVideoCameraId')==camera_id:return recording_status()
    raise ValueError('Another camera on this host is already recording; stop it before starting a second stream')
   if action=='stop' and state.get('manualVideoCameraId')!=camera_id:
    raise ValueError('This camera is not the active manual recording target')
  if action=='start':
   try:minutes=int(segment_minutes)
   except (TypeError,ValueError,OverflowError):raise ValueError('Segment length must be from 1 to 5 minutes')
   if not 1<=minutes<=5:raise ValueError('Segment length must be from 1 to 5 minutes')
   if not page.get('selected'):select_camera_page(node_id,camera_id)
   selected_page=next((item for item in _camera_page_snapshot()
                       if item.get('node')==node_id and item.get('cameraId')==camera_id and item.get('connected')),None)
   if not selected_page or not selected_page.get('selected'):
    raise OSError('Camera host did not select the requested camera; recording was not started')
   stream=_native_video_endpoint(recorder,catalog[recorder],force=True)
   if not stream:raise ValueError('This camera has no available native video stream; no low-frame-rate fallback was started')
   with RECORDING_LOCK:
    RECORDING_STATE[recorder].update(manualVideoCameraId=camera_id,
        manualVideoArchiveCameraId=page.get('archiveCameraId') or archive_camera_id(node_id,camera_id),
        manualVideoCameraLabel=str(page.get('label') or camera_id)[:120],manualVideoNode=node_id)
   try:set_manual_recording(recorder,'start',minutes)
   except Exception:
    with RECORDING_LOCK:RECORDING_STATE[recorder].update(manualVideoCameraId='',manualVideoArchiveCameraId='',manualVideoCameraLabel='',manualVideoNode='')
    raise
  else:set_manual_recording(recorder,'stop')
  return recording_status()
def remote_video_request(camera,payload):
 if not CFG.get('central'):return False
 source=next((x for x in CFG.get('sources',[]) if x.get('camera')==camera),None)
 if not source:return False
 try:
  body=json.dumps({'camera':camera,**payload},separators=(',',':')).encode()
  url=source.get('videoUrl') or source['url'].rstrip('/')+'/storage/trigger'
  request=urllib.request.Request(url,data=body,headers={'Content-Type':'application/json','User-Agent':'T-Camera-DVR/1'},method='POST')
  with urllib.request.urlopen(request,timeout=3) as response:return response.status==200
 except Exception as error:
  with RECORDING_LOCK:
   if camera in RECORDING_STATE:RECORDING_STATE[camera]['error']=('Pi3 local video unavailable: '+str(error))[:160]
  return False
def send_remote_video_trigger(camera,seconds):
 remote_video_request(camera,{'trigger':True,'motionVideo':True,'seconds':seconds})

def record_buffered_segment(camera,item,kind):
 """Capture locally without feeding full-rate 8-MP packets over Wi-Fi live."""
 source=buffered_dvr.source(CFG,camera)
 if not source:return False
 state_key='motionVideoState' if kind=='motion' else 'videoState'
 try:
  orientation=recorder_orientation(camera,item)
  with RECORDING_LOCK:
   state=RECORDING_STATE[camera]
   trigger_epoch=state.get('motionVideoTriggeredEpoch')
   if kind=='manual' and state.get('manualVideoCameraId')!=orientation['cameraId']:raise ValueError('Manual recording camera changed; the original target was not substituted')
   archive=state.get('manualVideoArchiveCameraId') or camera if kind=='manual' else camera
   if kind=='motion':
    remaining=state.get('motionVideoDeadlineMonotonic',0)-time.monotonic() if state.get('bufferedMotionWindowStarted') else RECORDING_POLICY[camera]['motionVideoSeconds']
    seconds=min(60,max(1,math.ceil(remaining)))
   else:seconds=min(60,int(state.get('manualVideoSegmentMinutes',3))*60 if kind=='manual' else 300)
  body=dict(id=uuid.uuid4().hex,cameraId=orientation['cameraId'],archiveCameraId=archive,seconds=seconds,kind=kind,orientation=orientation)
  if kind=='motion' and motion_monitor.pre_roll(globals(),camera):body['preRollSeconds']=motion_monitor.pre_roll(globals(),camera)
  def keep_recording():
   with RECORDING_LOCK:
    # The camera has a finite frame count. The trigger deadline decides
    # whether another segment starts, never whether to cut this one short.
    if kind=='motion':return bool(RECORDING_POLICY[camera].get('motionVideo'))
    return bool(RECORDING_POLICY[camera].get('continuousVideo') or RECORDING_STATE[camera].get('manualVideo'))
  def progress(job):
   label={'starting':'starting Â· local buffer','recording':'recording Â· local buffer','finalizing':'finalizing Â· local buffer','complete':'saved locally Â· awaiting verified archive','archived':'saved Â· verified archive'}.get(job['state'],job['state'])
   with RECORDING_LOCK:
    if kind=='motion' and job['state']=='recording' and not RECORDING_STATE[camera].get('bufferedMotionWindowStarted'):
     started=float(job.get('startedEpoch') or time.time())
     extend_motion_video_deadline(camera,started,capture_started=True,monotonic_epoch=time.monotonic()-max(0,time.time()-started))
     RECORDING_STATE[camera]['bufferedMotionWindowStarted']=started
    update={state_key:label,'bufferedVideoJob':body['id'],'bufferedVideoError':'','error':''}
    if kind=='motion':update.update(bufferedMotionState=label,motionVideoFrames=job.get('frames',0),motionVideoFile=job.get('name',''))
    else:update.update(frames=job.get('frames',0),videoFile=job.get('name',''))
    if kind=='manual':update['manualVideoState']=label
    RECORDING_STATE[camera].update(update)
  result=buffered_dvr.record(source['url'],body,keep_recording,progress)
  with RECORDING_LOCK:
   state=RECORDING_STATE[camera]
   state.update(lastVideoEpoch=time.time(),lastVideoFrames=result['frames'],bufferedVideoError='')
   if kind=='motion':
    state['lastMotionVideoEpoch']=time.time()
    if (state.get('motionVideoTriggeredEpoch')==trigger_epoch and seconds>=RECORDING_POLICY[camera]['motionVideoSeconds']) or state.get('motionVideoDeadlineMonotonic',0)<=time.monotonic()+1:
     state.update(motionVideoUntil=0,motionVideoDeadlineMonotonic=0,bufferedMotionWindowStarted=0)
    state['bufferedMotionState']='watching' if RECORDING_POLICY[camera]['motionVideo'] else 'off'
   if kind=='manual':
    state['manualVideoSegmentsSaved']=int(state.get('manualVideoSegmentsSaved',0))+1
    state['manualVideoFile']=result['name']
    if not state.get('manualVideo'):state['manualVideoState']='saved'
 except Exception as error:
  with RECORDING_LOCK:
   update={state_key:'retrying','bufferedVideoError':str(error)[:300],'error':str(error)[:300]}
   if kind=='motion':
    update.update(bufferedMotionState='retrying',lastMotionFailure=dict(epoch=time.time(),error=str(error)[:300],job=RECORDING_STATE[camera].get('bufferedVideoJob','')))
   if kind=='manual':update.update(manualVideo=False,manualVideoState='error')
   RECORDING_STATE[camera].update(update)
  time.sleep(2)
 return True
def fetch_jpeg(url):
 request=urllib.request.Request(url,headers={'User-Agent':'T-Camera-DVR/1'})
 with urllib.request.urlopen(request,timeout=8) as response:
  if response.headers.get_content_type()!='image/jpeg':raise OSError('Camera did not return JPEG')
  body=response.read(16*1024*1024+1)
 if not 1024<=len(body)<=16*1024*1024 or body[:2]!=b'\xff\xd8' or body[-2:]!=b'\xff\xd9':raise OSError('Camera frame was incomplete')
 return body
def _capture_space_available(root):
 try:
  probe=Path(root)
  while not probe.exists() and probe!=probe.parent:probe=probe.parent
  free=shutil.disk_usage(probe).free
  reserve=max(256*1024**2,int(CFG.get('minimumLocalFreeBytes',2*1024**3)))
  if free<reserve:raise OSError(f'Paused capture to protect system storage Â· {free//1024**2} MiB free, {reserve//1024**2} MiB reserved')
  return True
 except OSError as error:
  if 'Paused capture' in str(error):reason=str(error)
  else:reason='Paused capture to protect system storage Â· free space unavailable'
  return False,reason
def still_name(camera):
 now=datetime.now(timezone.utc);suffix={'pi3':'3','pi4':'4','cm5':'5'}.get(camera,'0')
 return 'history-'+now.strftime('%Y%m%d-%H%M%S-')+f'{now.microsecond//1000:03d}-{suffix}'
def write_dvr_still(camera,item,body,trigger,motion_percent=None):
 root=Path(CFG['photos']);root.mkdir(parents=True,exist_ok=True);stem=still_name(camera);image=root/(stem+'.jpg');meta=root/(stem+'.json');tmp=image.with_suffix('.jpg.partial')
 tmp.write_bytes(body);os.replace(tmp,image);stamp=time.time();os.utime(image,(stamp,stamp))
 payload={'source':'dvr-motion-still' if trigger=='motion-alert' else 'dvr-periodic-still','cameraId':camera,'cameraLabel':item.get('label',camera),'epoch':stamp,'jpegBytes':len(body),'trigger':'motion-alert-dvr-still' if trigger=='motion-alert' else 'scheduled-dvr-still','storageKey':stem}
 payload['orientation']=item.get('orientation');payload['originalUnmodified']=True
 if motion_percent is not None:payload['motionPercent']=round(motion_percent,2)
 temp=meta.with_suffix('.json.partial');temp.write_text(json.dumps(payload,separators=(',',':')));os.replace(temp,meta);os.utime(meta,(stamp,stamp));return stamp
def motion_frame(body):
 with Image.open(io.BytesIO(body)) as image:return bytes(image.convert('L').resize((96,72),Image.Resampling.BILINEAR).getdata())
def motion_percent(previous,current):
 if not previous or len(previous)!=len(current):return 0.0
 return 100.0*sum(abs(a-b)>=18 for a,b in zip(previous,current))/len(current)
def still_recorder(camera,item):
 previous=None;last_timed=0.0;last_capture=0.0;confirmations=0
 while True:
  with RECORDING_LOCK:policy=dict(RECORDING_POLICY.get(camera,{}));enabled=policy.get('intervalStills') or policy.get('motionStills') or policy.get('motionVideo') or motion_monitor.enabled(globals(),camera)
  if not enabled:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera].update(intervalStillState='off',motionStillState='off',motionVideoState='off',motionPercent=0.0)
   previous=None;confirmations=0;time.sleep(1);continue
  space=_capture_space_available(CFG['photos'])
  if space is not True:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera].update(intervalStillState='paused Â· low storage',motionStillState='paused Â· low storage',motionVideoState='paused Â· low storage',error=space[1])
   # Low storage prevents capture. Keep independent person checks running.
   if not motion_monitor.enabled(globals(),camera):
    time.sleep(5);continue
  try:
   oriented_item=dict(item,orientation=recorder_orientation(camera,item))
   body=fetch_jpeg(item['stillUrl']);now=time.time();percent=0.0;motion_trigger=False;advanced=None
   if policy.get('motionStills') or policy.get('motionVideo') or motion_monitor.enabled(globals(),camera):
    advanced=motion_monitor.evaluate(globals(),camera,item,body,oriented_item['orientation'],now)
    view_paused=bool(advanced and 'looking away from the saved zone view' in str(advanced.get('reason','')))
    with RECORDING_LOCK:RECORDING_STATE[camera]['motionViewPaused']=view_paused
    if advanced is not None:
     previous=None;confirmations=0;percent=advanced.get('changedPercent',0);motion_trigger=advanced.get('triggered') is True
    else:
     current=motion_frame(body);percent=motion_percent(previous,current);previous=current
     confirmations=confirmations+1 if percent>=policy['motionThresholdPercent'] else 0
     if confirmations>=2 and now-last_capture>=policy['motionCooldownSeconds']:motion_trigger=True;confirmations=0
   if space is not True:
    time.sleep(.35);continue
   if policy.get('intervalStills') and now-last_timed>=policy['stillIntervalSeconds']:
    stamp=write_dvr_still(camera,oriented_item,body,'timed');last_timed=stamp
    with RECORDING_LOCK:RECORDING_STATE[camera].update(lastStillEpoch=stamp,lastTrigger='timed',error='')
   if motion_trigger:
    last_capture=now
    if policy.get('motionStills'):
     stamp=write_dvr_still(camera,oriented_item,body,'motion-alert',percent)
     with RECORDING_LOCK:RECORDING_STATE[camera].update(lastStillEpoch=stamp,lastTrigger='motion-alert')
    if policy.get('motionVideo'):
     extend_motion_video_deadline(camera,now,policy['motionVideoSeconds'],monotonic_epoch=time.monotonic())
     if item.get('remoteVideo') and not _native_video_endpoint(camera,item):
      threading.Thread(target=send_remote_video_trigger,args=(camera,policy.get('motionVideoSeconds',30)),daemon=True).start()
    if advanced is not None:person_alerts.zone_trigger(globals(),camera,advanced,now,body,policy)
   with RECORDING_LOCK:RECORDING_STATE[camera].update(intervalStillState='active' if policy.get('intervalStills') else 'off',motionStillState='watching' if policy.get('motionStills') else 'off',motionVideoState='recording' if RECORDING_STATE[camera].get('motionVideoUntil',0)>now else ('watching' if policy.get('motionVideo') else 'off'),motionPercent=round(percent,2),error='')
  except Exception as error:
   with RECORDING_LOCK:RECORDING_STATE[camera].update(error=str(error)[:160])
  time.sleep(.35 if motion_monitor.enabled(globals(),camera) else 1)
def finish_video(process,temp,final,expected_duration=None,target_fps=None):
 try:
  if process.stdin:process.stdin.close()
  process.wait(timeout=60)
 except Exception:
  process.terminate()
  try:process.wait(timeout=4)
  except Exception:process.kill()
 if process.returncode!=0:return False
 if temp.is_file() and temp.stat().st_size>1024:
  if expected_duration is not None and target_fps is not None and not _recorded_video_matches(temp,expected_duration,target_fps):return False
  os.replace(temp,final);return True
 temp.unlink(missing_ok=True);return False
def video_recorder(camera,item):
 # After a restart, require the resume margin if continuous mode is already on.
 held=True
 while True:
  with RECORDING_LOCK:
   continuous=bool(RECORDING_POLICY.get(camera,{}).get('continuousVideo',False))
   state=RECORDING_STATE.get(camera,{})
   manual=bool(state.get('manualVideo'))
   segment_minutes=int(state.get('manualVideoSegmentMinutes',3) or 3)
   manual_archive_camera=str(state.get('manualVideoArchiveCameraId') or camera)
  enabled=continuous or manual
  guard=globals().get('library_space_guard')
  reason=guard.continuous_hold(held) if continuous and not manual and guard else ''
  if reason or held:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:
     RECORDING_STATE[camera]['continuousHold']=reason
     if reason:RECORDING_STATE[camera]['videoState']='paused - DVR reserve'
   held=bool(reason)
   if held:
    time.sleep(5);continue
  if not enabled:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera]['videoState']='off'
   time.sleep(1);continue
  if record_buffered_segment(camera,item,'manual' if manual and not continuous else 'dvr'):continue
  root=Path(CFG['videos']);space=_capture_space_available(root)
  if space is not True:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera].update(videoState='paused Â· low storage',error=space[1])
   time.sleep(5);continue
  stream=_native_video_endpoint(camera,item)
  if manual and not continuous and not stream:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera].update(manualVideo=False,manualVideoState='error',error='Native camera stream stopped; manual recording was stopped to avoid a low-frame-rate fallback')
   continue
  if item.get('remoteVideo') and not stream:
   with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='remote source',error='')
   time.sleep(2);continue
  root=Path(CFG['videos']);root.mkdir(parents=True,exist_ok=True);stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S');manual_segment=manual and not continuous;prefix='manual' if manual_segment else 'dvr';capture_identity=manual_archive_camera if manual_segment else camera;suffix='-'+uuid.uuid4().hex[:8] if manual_segment else '';final=root/f'{prefix}-{capture_identity}-{stamp}{suffix}.mkv';temp=final.with_suffix('.mkv.partial');process=None;started=time.monotonic();frames=0;segment_seconds=segment_minutes*60 if manual_segment else 300;ingest_stop=None;ingest_thread=None;ingest_state=None
  try:
   orientation=recorder_orientation(camera,item)
   if stream:
    process,ingest_stop,ingest_thread,ingest_state=start_native_stream(stream,temp)
    with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='recording Â· native stream',manualVideoState='recording' if manual_segment else RECORDING_STATE[camera].get('manualVideoState','off'),videoFile=final.name,videoSourceFps=stream['state']['fps'],videoSourceWidth=stream['state']['width'],videoSourceHeight=stream['state']['height'],error='')
    while time.monotonic()-started<segment_seconds:
     with RECORDING_LOCK:
      if not (RECORDING_POLICY.get(camera,{}).get('continuousVideo',False) or RECORDING_STATE.get(camera,{}).get('manualVideo',False)):break
     if process.poll() is not None:break
     with ingest_state['lock']:frames=ingest_state['frames'];ingest_error=ingest_state.get('error','')
     if ingest_error:
      with RECORDING_LOCK:RECORDING_STATE[camera].update(streamError=ingest_error)
     if frames==0 and time.monotonic()-started>8:raise OSError('Native MJPEG source produced no complete frames'+(': '+ingest_error if ingest_error else ''))
     with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='recording Â· native stream',frames=frames,error='')
     time.sleep(.5)
    saved=finish_native_stream(process,temp,final,ingest_stop,ingest_thread,ingest_state);process=None;ingest_thread=None
   else:
    process=subprocess.Popen(['/usr/bin/ffmpeg','-hide_banner','-loglevel','error','-f','image2pipe','-framerate','2','-vcodec','mjpeg','-i','pipe:0','-an','-c:v','copy','-f','matroska',str(temp)],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='recording',videoFile=final.name,error='')
    while time.monotonic()-started<segment_seconds:
     with RECORDING_LOCK:
      if not (RECORDING_POLICY.get(camera,{}).get('continuousVideo',False) or RECORDING_STATE.get(camera,{}).get('manualVideo',False)):break
     try:
      process.stdin.write(fetch_jpeg(item['stillUrl']));process.stdin.flush();frames+=1
      with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='recording',frames=frames,error='')
     except Exception as error:
      with RECORDING_LOCK:RECORDING_STATE[camera].update(videoState='retrying',error=str(error)[:160])
     time.sleep(.5)
    saved=finish_video(process,temp,final);process=None
   if saved:
    write_video_orientation(final,orientation,capture_identity)
    with RECORDING_LOCK:
     state=RECORDING_STATE[camera];state.update(lastVideoEpoch=time.time(),videoState='segment saved',lastVideoFrames=frames)
     if manual_segment:
      state['manualVideoSegmentsSaved']=int(state.get('manualVideoSegmentsSaved',0))+1
      state['manualVideoFile']=final.name
      state['manualVideoState']='recording' if state.get('manualVideo') else 'saved'
  except Exception as error:
   if process is not None:
    recovered=finish_native_stream(process,temp,final,ingest_stop,ingest_thread,ingest_state) if ingest_thread is not None else finish_video(process,temp,final)
    if recovered:write_video_orientation(final,orientation,capture_identity)
   with RECORDING_LOCK:
    state=RECORDING_STATE[camera];state.update(videoState='retrying',error=str(error)[:160])
    if manual_segment:state.update(manualVideo=False,manualVideoState='error')
   time.sleep(3)
def motion_video_recorder(camera,item):
 while True:
  with RECORDING_LOCK:enabled=RECORDING_POLICY.get(camera,{}).get('motionVideo',False);until=RECORDING_STATE.get(camera,{}).get('motionVideoDeadlineMonotonic',0)
  if not enabled or until<=time.monotonic():
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:
     state=RECORDING_STATE[camera]
     state.update(motionVideoState='watching' if enabled else 'off',bufferedMotionWindowStarted=0)
     if state.get('bufferedMotionState')=='retrying':
      state.pop('bufferedMotionState',None)
      failure=state.get('lastMotionFailure') or {}
      if failure.get('job')==state.get('bufferedVideoJob',''):
       for key in ('bufferedVideoError','error'):
        if state.get(key)==failure.get('error'):state[key]=''
   time.sleep(.5);continue
  if record_buffered_segment(camera,item,'motion'):continue
  root=Path(CFG['videos']);space=_capture_space_available(root)
  if space is not True:
   with RECORDING_LOCK:
    if camera in RECORDING_STATE:RECORDING_STATE[camera].update(motionVideoState='paused Â· low storage',error=space[1])
   time.sleep(5);continue
  stream=_native_video_endpoint(camera,item)
  if item.get('remoteVideo') and not stream:
   with RECORDING_LOCK:RECORDING_STATE[camera]['motionVideoState']='remote source'
   time.sleep(.5);continue
  root=Path(CFG['videos']);root.mkdir(parents=True,exist_ok=True);stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S');final=root/f'motion-{camera}-{stamp}.mkv';temp=final.with_suffix('.mkv.partial');process=None;frames=0;started=time.monotonic();ingest_stop=None;ingest_thread=None;ingest_state=None
  try:
   orientation=recorder_orientation(camera,item)
   if stream:
    process,ingest_stop,ingest_thread,ingest_state=start_native_stream(stream,temp)
    capture_started=wait_for_capture_frame(process,ingest_state)
    capture_started_monotonic=time.monotonic();target_fps=float(stream['state'].get('targetFps') or stream['state']['fps'])
    extend_motion_video_deadline(camera,capture_started,capture_started=True,monotonic_epoch=capture_started_monotonic)
    with RECORDING_LOCK:RECORDING_STATE[camera].update(motionVideoState='recording Â· native stream',motionVideoFile=final.name,motionSourceFps=stream['state']['fps'],motionSourceWidth=stream['state']['width'],motionSourceHeight=stream['state']['height'],error='')
    capture_window_completed=False
    while True:
     with RECORDING_LOCK:enabled=RECORDING_POLICY.get(camera,{}).get('motionVideo',False);until=RECORDING_STATE[camera].get('motionVideoDeadlineMonotonic',0)
     if not enabled:break
     if process.poll() is not None:raise OSError('Video encoder stopped before the selected recording duration was reached')
     with ingest_state['lock']:frames=ingest_state.get('outputFrames',0);ingest_error=ingest_state.get('error','')
     if not ingest_thread.is_alive() and time.monotonic()<until:raise OSError('Native capture stream stopped before the selected video duration was recorded')
     if motion_video_window_complete(time.monotonic(),until,capture_started_monotonic,frames,target_fps):capture_window_completed=True;break
     if ingest_error:
      with RECORDING_LOCK:RECORDING_STATE[camera].update(streamError=ingest_error)
     if frames==0 and time.monotonic()-started>8:raise OSError('Native MJPEG source produced no complete frames'+(': '+ingest_error if ingest_error else ''))
     with RECORDING_LOCK:RECORDING_STATE[camera].update(motionVideoState='recording Â· native stream',motionVideoFrames=frames,error='')
     time.sleep(.25)
    expected_duration=max(0.0,(until-capture_started_monotonic) if capture_window_completed else (time.monotonic()-capture_started_monotonic))
    saved=finish_native_stream(process,temp,final,ingest_stop,ingest_thread,ingest_state,expected_duration,target_fps);process=None;ingest_thread=None
    if not saved:raise OSError('Finalized video did not match the selected duration and frame rate; incomplete clip was retained for diagnosis')
   else:
    process=subprocess.Popen(['/usr/bin/ffmpeg','-hide_banner','-loglevel','error','-f','image2pipe','-framerate','2','-vcodec','mjpeg','-i','pipe:0','-an','-c:v','copy','-f','matroska',str(temp)],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    ingest_stop=threading.Event();ingest_state={'lock':threading.Lock(),'frames':0,'outputFrames':0,'latestFrame':None,'lastFrameAt':0.0,'firstOutputEpoch':0.0,'response':None,'error':''}
    ingest_thread=threading.Thread(target=_still_stream_pump,args=(item['stillUrl'],process,ingest_stop,ingest_state),daemon=True,name='dvr-still-motion-'+camera);ingest_thread.start()
    capture_started=wait_for_capture_frame(process,ingest_state)
    capture_started_monotonic=time.monotonic();target_fps=2.0
    extend_motion_video_deadline(camera,capture_started,capture_started=True,monotonic_epoch=capture_started_monotonic)
    with RECORDING_LOCK:RECORDING_STATE[camera].update(motionVideoState='recording Â· still fallback',motionVideoFile=final.name,error='')
    while True:
     with RECORDING_LOCK:enabled=RECORDING_POLICY.get(camera,{}).get('motionVideo',False);until=RECORDING_STATE[camera].get('motionVideoDeadlineMonotonic',0)
     if not enabled:break
     with ingest_state['lock']:frames=ingest_state.get('outputFrames',0);ingest_error=ingest_state.get('error','')
     required_frames=motion_video_required_frames(capture_started_monotonic,until,target_fps)
     if not ingest_thread.is_alive() and frames<required_frames:raise OSError('Still capture stream stopped before the selected video duration was recorded')
     if motion_video_window_complete(time.monotonic(),until,capture_started_monotonic,frames,target_fps):break
     with RECORDING_LOCK:RECORDING_STATE[camera].update(motionVideoState='recording Â· still fallback',motionVideoFrames=frames,streamError=ingest_error,error='')
     time.sleep(.1)
    saved=finish_native_stream(process,temp,final,ingest_stop,ingest_thread,ingest_state);process=None;ingest_thread=None
   if saved:write_video_orientation(final,orientation,camera)
   with RECORDING_LOCK:RECORDING_STATE[camera].update(motionVideoState='watching' if RECORDING_POLICY[camera]['motionVideo'] else 'off',lastMotionVideoEpoch=time.time() if saved else None)
  except Exception as error:
   if process is not None:
    if ingest_thread is not None:abort_native_stream(process,temp,ingest_stop,ingest_thread,ingest_state)
    else:
     try:process.terminate();process.wait(timeout=3)
     except Exception:
      try:process.kill();process.wait(timeout=2)
      except Exception:pass
   with RECORDING_LOCK:RECORDING_STATE[camera].update(motionVideoState='retrying',error=str(error)[:160])
   time.sleep(2)
def start_recorders():
 load_recording_policy()
 for camera,item in recorder_catalog().items():
  threading.Thread(target=still_recorder,args=(camera,item),daemon=True,name='dvr-still-'+camera).start()
  threading.Thread(target=video_recorder,args=(camera,item),daemon=True,name='dvr-video-'+camera).start()
  threading.Thread(target=motion_video_recorder,args=(camera,item),daemon=True,name='dvr-motion-video-'+camera).start()
def status():
 with LOCK:data=json.loads(json.dumps(STATE));data['localFiles']=len(FILES)
 recording=recording_status();data.update(camera=CFG['camera'],localFallback=True,recordingActive=any(item['continuousVideo'] or item['motionVideo'] or item['intervalStills'] or item['motionStills'] or item.get('manualVideo',False) for item in recording['cameras']),recordingNote=recording['note'],recording=recording)
 if CFG.get('central'):
  try:
   with external() as root:
    s=os.statvfs(root);data['drive']={'available':True,'totalBytes':s.f_blocks*s.f_frsize,'freeBytes':s.f_bavail*s.f_frsize}
  except Exception as e:data.update(mode='local-fallback',message=str(e)+'; local captures continue',drive={'available':False})
  with database() as db:data['mirrored']=db.execute('SELECT COUNT(*) FROM files').fetchone()[0]
 return data
def library_inventory():
 if not CFG.get('central'):raise OSError('The searchable Camera Library is hosted on the central device')
 with database() as db:
  counts={row['camera']:{'files':0,'bytes':0,'photos':0,'videos':0,'photoBytes':0,'videoBytes':0} for row in db.execute('SELECT camera FROM files GROUP BY camera')}
  for row in db.execute('SELECT camera,kind,COUNT(*) AS files,COALESCE(SUM(bytes),0) AS bytes FROM files GROUP BY camera,kind'):
   entry=counts.setdefault(row['camera'],{'files':0,'bytes':0,'photos':0,'videos':0,'photoBytes':0,'videoBytes':0})
   entry['files']+=row['files'];entry['bytes']+=row['bytes']
   if row['kind'] in ('photos','videos'):
    entry[row['kind']]+=row['files'];entry['photoBytes' if row['kind']=='photos' else 'videoBytes']+=row['bytes']
 labels={camera:item.get('label') or item.get('name') or camera for camera,item in recorder_catalog().items()}
 labels.update({str(item.get('camera')):str(item.get('label') or item.get('name') or item.get('camera')) for item in CFG.get('sources',[]) if isinstance(item,dict) and item.get('camera')})
 labels.update({str(item.get('archiveCameraId')):str(item.get('label') or item.get('model') or item.get('cameraId') or item.get('archiveCameraId'))
                 for item in _camera_page_snapshot() if item.get('archiveCameraId')})
 with RECORDING_LOCK:
  labels.update({str(item.get('manualVideoArchiveCameraId')):str(item.get('manualVideoCameraLabel'))
                 for item in RECORDING_STATE.values()
                 if item.get('manualVideoArchiveCameraId') and item.get('manualVideoCameraLabel')})
 ids=set(counts)|configured_camera_ids()
 cameras=[{'id':camera,'label':str(labels.get(camera,camera))[:120],**counts.get(camera,{'files':0,'bytes':0,'photos':0,'videos':0,'photoBytes':0,'videoBytes':0})} for camera in sorted(ids)]
 drive={'available':False,'freeBytes':0,'totalBytes':0}
 try:
  with external(require_reserve=False) as root:
   info=os.statvfs(root);drive={'available':True,'freeBytes':info.f_bavail*info.f_frsize,'totalBytes':info.f_blocks*info.f_frsize}
 except OSError:pass
 return {'cameras':cameras,'totalFiles':sum(item['files'] for item in cameras),'totalBytes':sum(item['bytes'] for item in cameras),'drive':drive}
def _pipeline_targets(camera):
 nodes={str(CFG.get('camera','')):'http://127.0.0.1'} if local_camera_node_enabled() else {}
 for item in CFG.get('sources',[]):
  if isinstance(item,dict) and item.get('camera') and item.get('url'):
   nodes.setdefault(str(item['camera']),str(item.get('controlUrl') or item['url']).rstrip('/'))
 if camera=='*':return sorted(nodes.items())
 if camera not in nodes:raise ValueError(f'No configured live pipeline endpoint for device {camera}; the archive was not changed')
 return [(camera,nodes[camera])]
def _clear_device_pipeline(camera):
 targets=_pipeline_targets(camera);completed=[]
 # Check every selected host before issuing the first destructive request. This
 # avoids the common all-devices case where a known-offline host would otherwise
 # be discovered only after earlier hosts had already been cleared.
 for device,url in targets:
  parsed=urllib.parse.urlsplit(url)
  try:address=ipaddress.ip_address(parsed.hostname or '')
  except ValueError:raise ValueError(f'Pipeline endpoint for {device} is not a literal LAN address')
  if parsed.scheme not in ('http','https') or not address.is_private or parsed.username or parsed.password or parsed.query or parsed.fragment:
   raise ValueError(f'Pipeline endpoint for {device} is not an approved private device address')
  try:
   # The camera host's public /status route is intentionally human-readable
   # text. /monitor/health is its stable, read-only JSON readiness endpoint.
   status=request_json(url.rstrip('/')+'/monitor/health',timeout=4)
   if not isinstance(status,dict) or int(status.get('pipelineCleanupVersion',0))<1:
    raise OSError('host does not advertise safe queued-pipeline cleanup support')
  except Exception as error:
   raise OSError(f'Preflight failed for {device}: {str(error)[:160]}; nothing was cleared')
 for device,url in targets:
  parsed=urllib.parse.urlsplit(url)
  try:address=ipaddress.ip_address(parsed.hostname or '')
  except ValueError:raise ValueError(f'Pipeline endpoint for {device} is not a literal LAN address')
  if parsed.scheme not in ('http','https') or not address.is_private or parsed.username or parsed.password or parsed.query or parsed.fragment:
   raise ValueError(f'Pipeline endpoint for {device} is not an approved private device address')
  request=urllib.request.Request(url.rstrip('/')+'/archive/delete-all?confirm=DELETE_ALL',data=b'',headers={'Content-Type':'application/json'},method='POST')
  try:
   with urllib.request.urlopen(request,timeout=120) as response:
    payload=json.loads(response.read(4096) or b'{}')
    if (response.status!=200 or not payload.get('deletedAll')
        or int(payload.get('pipelineCleanupVersion',0))<1):
     raise OSError('device did not confirm versioned archive and pipeline deletion')
    completed.append({'camera':device,'files':int(payload.get('files',0)),'pipelineStages':int(payload.get('pipelineStages',0)),'cameraRingAttempted':bool(payload.get('cameraRingAttempted',False)),'cameraRingCleared':bool(payload.get('cameraRingCleared',False))})
  except Exception as error:
   completed_names=', '.join(item['camera'] for item in completed)
   partial=f' Pipeline data may already be cleared on: {completed_names}.' if completed_names else ''
   raise OSError(f'Pipeline cleanup stopped at {device}: {str(error)[:120]}; central library items were retained.{partial}')
 return completed
def _catalog_path_parts(row):
 camera=str(row['camera']);media_id=str(row['id']);kind=str(row['kind']);name=str(row['name'])
 if not re.fullmatch(r'[a-z0-9_-]{1,40}',camera) or not re.fullmatch(r'[a-f0-9]{64}',media_id):
  raise OSError('Refusing an invalid camera or media identity in the catalog')
 if kind not in ('photos','videos') or not re.fullmatch(r'[A-Za-z0-9_.-]{1,180}',name) or '..' in name:
  raise OSError('Refusing an invalid media name or type in the catalog')
 rel=PurePosixPath(str(row['path']))
 expected=PurePosixPath(camera,kind,*rel.parts[2:3],media_id[:16]+'-'+name)
 valid=(not rel.is_absolute() and '..' not in rel.parts and len(rel.parts)==4
        and re.fullmatch(r'\d{4}-\d{2}-\d{2}',rel.parts[2]) is not None
        and rel==expected)
 if not valid:raise OSError(f'Refusing unsafe archive path in catalog for {camera}/{name}')
 return rel
def _delete_library_records(camera,job_id,before_epoch=None,progress_state=None,progress_lock=None):
 removed=0;removed_bytes=0
 progress_state=progress_state if progress_state is not None else PURGE_STATE
 progress_lock=progress_lock if progress_lock is not None else PURGE_STATE_LOCK
 with LIBRARY_LOCK, external(require_reserve=False) as root, database() as db:
  clauses=[];args=[]
  if camera!='*':clauses.append('camera=?');args.append(camera)
  if before_epoch is not None:clauses.append('epoch>0 AND epoch<?');args.append(float(before_epoch))
  query='SELECT camera,id,name,kind,bytes,mtime,epoch,path FROM files'
  if clauses:query+=' WHERE '+' AND '.join(clauses)
  query+=' ORDER BY camera,kind,epoch'
  rows=db.execute(query,args).fetchall();total=len(rows)
  message='Removing expired archive media and matching metadata' if before_epoch is not None else 'Removing indexed archive files and cache entries'
  with progress_lock:progress_state.update(state='deleting-library',message=message,progress=0,total=total,deletedFiles=0,deletedBytes=0)
  for index,row in enumerate(rows,1):
   rel=_catalog_path_parts(row)
   path=root.joinpath(*rel.parts)
   if any((root/Path(*rel.parts[:part])).is_symlink() for part in range(1,len(rel.parts)+1)):
    raise OSError(f'Refusing symlink in archive path for {row["camera"]}/{row["name"]}')
   if before_epoch is not None:
    db.execute('INSERT OR REPLACE INTO archive_retention_tombstones(camera,id,name,kind,bytes,mtime,expired_epoch,created_epoch) VALUES(?,?,?,?,?,?,?,?)',
               (row['camera'],row['id'],row['name'],row['kind'],row['bytes'],row['mtime'],row['epoch'],time.time()))
   if path.exists():
    if not path.is_file():raise OSError(f'Refusing non-file archive entry for {row["camera"]}/{row["name"]}')
    path.unlink();removed_bytes+=int(row['bytes'])
   for cache in (THUMB_CACHE/(str(row['id'])+'.jpg'),PLAY_CACHE/(str(row['id'])+'.mp4')):
    if cache.is_file() and not cache.is_symlink():cache.unlink()
   if re.fullmatch(r'[a-f0-9]{64}',str(row['id'])):
    for directory in (THUMB_CACHE,PLAY_CACHE):
     for cache in directory.glob(str(row['id'])+'.*'):
      if re.fullmatch(re.escape(str(row['id']))+r'\.[a-f0-9]{20}\.(?:jpg|mp4)',cache.name) and cache.is_file() and not cache.is_symlink():cache.unlink()
   db.execute('DELETE FROM media_analysis WHERE camera=? AND id=?',(row['camera'],row['id']))
   db.execute('DELETE FROM media_source_analysis WHERE camera=? AND id=?',(row['camera'],row['id']))
   db.execute('DELETE FROM media_orientation WHERE camera=? AND id=?',(row['camera'],row['id']))
   db.execute('DELETE FROM files WHERE camera=? AND id=?',(row['camera'],row['id']));removed+=1
   if index%200==0:
    db.commit()
    with progress_lock:progress_state.update(progress=index,deletedFiles=removed,deletedBytes=removed_bytes)
  db.commit()
  with progress_lock:progress_state.update(progress=total,deletedFiles=removed,deletedBytes=removed_bytes)
 return {'files':removed,'bytes':removed_bytes,'unavailableRows':max(0,total-removed)}
def _purge_worker(camera,include_pipeline,job_id):
 try:
  if include_pipeline:
   with PURGE_STATE_LOCK:PURGE_STATE.update(state='clearing-pipeline',message='Contacting the selected camera host(s) to clear event queues')
   cleared=_clear_device_pipeline(camera)
  else:cleared=[]
  result=_delete_library_records(camera,job_id)
  if camera==CFG.get('camera'):
   try:scan()
   except Exception:pass
  with PURGE_STATE_LOCK:PURGE_STATE.update(state='complete',message='Selected Camera Library items and requested pipeline data were cleared',progress=result['files'],total=result['files'],deletedFiles=result['files'],deletedBytes=result['bytes'],pipeline=cleared,error='')
 except Exception as error:
  with PURGE_STATE_LOCK:PURGE_STATE.update(state='failed',message='Cleanup stopped safely; review the details before retrying',error=str(error)[:240])
 finally:PURGE_LOCK.release()
def start_library_purge(camera,confirm,include_pipeline):
 if camera!='*' and not re.fullmatch(r'[a-z0-9_-]{1,40}',str(camera)):raise ValueError('Select one discovered device or All devices')
 expected='DELETE ALL' if camera=='*' else 'DELETE '+str(camera)
 if confirm!=expected:raise ValueError('Confirmation text does not match the selected delete scope')
 inventory=library_inventory();known={item['id'] for item in inventory['cameras']}
 if camera!='*' and camera not in known:raise ValueError('That device is not in the current library inventory')
 # Confirm the external library is reachable before touching any device-side
 # pipeline files. Purging should never clear queues and then discover that the
 # corresponding searchable archive cannot be updated.
 with external(require_reserve=False):pass
 if include_pipeline:
  _pipeline_targets(camera)
 if not PURGE_LOCK.acquire(blocking=False):raise RuntimeError('Another library cleanup is already running')
 job_id=uuid.uuid4().hex[:16]
 with PURGE_STATE_LOCK:PURGE_STATE.clear();PURGE_STATE.update(id=job_id,state='queued',message='Preparing safe cleanup',camera=camera,progress=0,total=0,deletedFiles=0,deletedBytes=0,error='',pipeline=[])
 threading.Thread(target=_purge_worker,args=(camera,include_pipeline,job_id),daemon=True,name='camera-library-purge-'+job_id).start()
 return {'jobId':job_id,'state':'queued','camera':camera,'includePipeline':include_pipeline}
def retention_status():
 settings=archive_retention.load_settings(RETENTION_CONFIG)
 preview=archive_retention.preview(BASE/'catalog.sqlite',settings['retentionDays'])
 with RETENTION_STATE_LOCK:job=dict(RETENTION_STATE)
 return {'settings':settings,'preview':preview,'job':job}
def _retention_worker(job_id,days,origin,cutoff):
 try:
  result=_delete_library_records('*',job_id,before_epoch=cutoff,
                                 progress_state=RETENTION_STATE,progress_lock=RETENTION_STATE_LOCK)
  with RETENTION_STATE_LOCK:RETENTION_STATE.update(
   state='complete',message='Expired DVR archive items were removed; matching analysis metadata and caches were cleared',
   progress=result['files'],total=result['files'],deletedFiles=result['files'],deletedBytes=result['bytes'],
   unavailableRows=result['unavailableRows'],error='')
 except Exception as error:
  with RETENTION_STATE_LOCK:RETENTION_STATE.update(
   state='failed',message='Retention stopped safely; review the details before retrying',error=str(error)[:240])
 finally:PURGE_LOCK.release()
def start_archive_retention(origin='manual',confirmed=False):
 if confirmed is not True:raise ValueError('Explicit confirmation is required to delete expired archive media')
 if origin not in ('manual','schedule'):raise ValueError('Unknown retention run origin')
 settings=archive_retention.load_settings(RETENTION_CONFIG)
 days=settings['retentionDays'];cutoff=time.time()-days*86400
 # Refuse to begin unless the known external archive is mounted. This is not
 # gated by Coral state, CPU, motion, or the archive-backfill schedule.
 with external(require_reserve=False):pass
 if not PURGE_LOCK.acquire(blocking=False):raise RuntimeError('Another library cleanup is already running')
 job_id=uuid.uuid4().hex[:16]
 preview=archive_retention.preview(BASE/'catalog.sqlite',days)
 if not preview.get('available'):
  PURGE_LOCK.release()
  raise RuntimeError(str(preview.get('error') or 'Library expiry preview is unavailable; nothing was deleted'))
 with RETENTION_STATE_LOCK:RETENTION_STATE.clear();RETENTION_STATE.update(
  id=job_id,state='queued',message='Preparing expired DVR archive cleanup',origin=origin,
  retentionDays=days,cutoffEpoch=cutoff,progress=0,total=int(preview.get('items',0)),
  deletedFiles=0,deletedBytes=0,error='')
 threading.Thread(target=_retention_worker,args=(job_id,days,origin,cutoff),daemon=True,
                   name='camera-archive-retention-'+job_id).start()
 return {'jobId':job_id,'state':'queued','origin':origin,'retentionDays':days,
         'expiredItems':int(preview.get('items',0)),'estimatedBytes':int(preview.get('bytes',0))}
def _last_scheduled_retention_date():
 try:
  value=json.loads(RETENTION_SCHEDULE_STATE.read_text(encoding='utf-8'))
  return str(value.get('lastScheduledDate','')) if isinstance(value,dict) else ''
 except (OSError,ValueError,TypeError):return ''
def _mark_scheduled_retention_date(day):
 RETENTION_SCHEDULE_STATE.parent.mkdir(parents=True,exist_ok=True)
 temporary=RETENTION_SCHEDULE_STATE.with_suffix('.tmp')
 temporary.write_text(json.dumps({'lastScheduledDate':str(day)},separators=(',',':'))+'\n',encoding='utf-8')
 os.chmod(temporary,0o600);os.replace(temporary,RETENTION_SCHEDULE_STATE)
def archive_retention_scheduler():
 while True:
  try:
   if CFG.get('central'):
    settings=archive_retention.load_settings(RETENTION_CONFIG);now=datetime.now()
    if archive_retention.run_is_due(settings,now,_last_scheduled_retention_date()):
     try:start_archive_retention(origin='schedule',confirmed=True)
     except RuntimeError:pass
     else:_mark_scheduled_retention_date(now.date().isoformat())
  except Exception as error:
   with RETENTION_STATE_LOCK:
    if RETENTION_STATE.get('state') not in ('queued','deleting-library'):
     RETENTION_STATE.update(state='failed',message='Scheduled retention could not start',error=str(error)[:200])
  time.sleep(30)
def indexed_path(row,root=None):
 rel=Path(row['path'])
 if rel.is_absolute() or '..' in rel.parts:raise OSError('Unsafe indexed path')
 if root is not None:
  path=root/rel
  if any((root/Path(*rel.parts[:i])).is_symlink() for i in range(1,len(rel.parts)+1)):raise OSError('Unsafe indexed file')
  return path
 if row['camera']==CFG['camera']:return safe_source(row['kind'],row['name'])
 return None
def read_sidecar(db,row,name,root=None):
 sidecar=db.execute('SELECT * FROM files WHERE camera=? AND kind=? AND name=?',(row['camera'],row['kind'],name)).fetchone()
 if not sidecar:return {}
 try:
  if root is not None:
   path=indexed_path(sidecar,root)
   if path and path.is_file():return json.loads(path.read_text(errors='replace'))
  elif CFG.get('central'):
   # Legacy event analyses were archived as independent catalog items. Resolve
   # their immutable archive paths through the same verified mount guard.
   with external(require_reserve=False) as archive_root:
    path=indexed_path(sidecar,archive_root)
    if path and path.is_file():return json.loads(path.read_text(errors='replace'))
  else:
   path=indexed_path(sidecar)
   if path and path.is_file():return json.loads(path.read_text(errors='replace'))
 except Exception:pass
 return {}

def item_orientation(db,row,root=None):
 """Freeze this source revision's orientation, independent of future settings."""
 saved=db.execute('SELECT * FROM media_orientation WHERE camera=? AND id=?',(row['camera'],row['id'])).fetchone()
 if saved and (saved['source_sha'],saved['source_bytes'],saved['source_mtime'])==(row['sha'],row['bytes'],row['mtime']):
  try:return json.loads(saved['payload'])
  except (ValueError,TypeError):pass
 meta=read_sidecar(db,row,Path(row['name']).stem+'.json',root)
 if not isinstance(meta,dict):meta={}
 value=meta.get('orientation') if isinstance(meta,dict) else None
 basis='capture-time'
 if not isinstance(value,dict):
  # Legacy recordings had no snapshot. Infer only from an EXACT archive camera
  # mapping (or a sidecar's physical ID), never today's default on that host.
  pages=_camera_page_snapshot()
  physical=str(meta.get('hardwareCameraId') or '') if isinstance(meta,dict) else ''
  candidates=[p for p in pages if p.get('archiveCameraId')==row['camera'] or
              (physical and p.get('cameraId')==physical and p.get('recorderId')==row['camera'])]
  identities={(str(p.get('node')),str(p.get('cameraId'))) for p in candidates if p.get('node') and p.get('cameraId')}
  if len(identities)!=1:return {'available':False,'basis':'unknown-legacy'}
  node_id,camera_id=next(iter(identities));key=(node_id,camera_id)
  with ORIENTATION_CACHE_LOCK:
   cached=ORIENTATION_CACHE.get(key)
   if cached and time.monotonic()-cached[0]<10:value=cached[1]
   else:
    try:value=capture_orientation(node_id,camera_id)
    except Exception:value=None
    ORIENTATION_CACHE[key]=(time.monotonic(),value)
  if not value:return {'available':False,'basis':'unknown-legacy'}
  basis='legacy-camera-profile'
 try:profile=media_orientation.normalize(value,str(meta.get('hardwareCameraId') or '') or None)
 except ValueError:return {'available':False,'basis':'invalid-snapshot'}
 profile.update(available=True,basis=value.get('basis',basis) if basis=='capture-time' else basis)
 db.execute('INSERT OR REPLACE INTO media_orientation VALUES(?,?,?,?,?,?)',
            (row['camera'],row['id'],row['sha'],row['bytes'],row['mtime'],json.dumps(profile,separators=(',',':'))))
 return profile
def stored_analysis(db,row):
 """Return only analysis that still matches this exact catalogued source."""
 try:
  record=db.execute('SELECT source_sha,source_bytes,source_mtime,payload FROM media_analysis WHERE camera=? AND id=?',(row['camera'],row['id'])).fetchone()
  if not record:return {}
  if (str(record['source_sha'] or '')!=str(row['sha'] or '')
      or int(record['source_bytes'] or 0)!=int(row['bytes'] or 0)
      or int(record['source_mtime'] or 0)!=int(row['mtime'] or 0)):
   return {}
  payload=json.loads(record['payload'])
  return payload if isinstance(payload,dict) else {}
 except (sqlite3.Error,ValueError,TypeError,KeyError):return {}
def stored_source_analysis(db,row,provider):
 """Read another detector's metadata only when its source revision still matches."""
 if provider!='pixy':return {}
 try:
  record=db.execute('SELECT source_sha,source_bytes,source_mtime,payload FROM media_source_analysis WHERE camera=? AND id=? AND provider=?',(row['camera'],row['id'],provider)).fetchone()
  if not record:return {}
  if (str(record['source_sha'] or '')!=str(row['sha'] or '')
      or int(record['source_bytes'] or 0)!=int(row['bytes'] or 0)
      or int(record['source_mtime'] or 0)!=int(row['mtime'] or 0)):
   return {}
  payload=json.loads(record['payload'])
  return payload if isinstance(payload,dict) and payload.get('complete') is True else {}
 except (sqlite3.Error,ValueError,TypeError,KeyError):return {}
def analysis_detections(analysis):
 if not isinstance(analysis,dict):return []
 detections=list(analysis.get('detections') or [])
 for frame in analysis.get('frames') or []:
  if isinstance(frame,dict):detections.extend(frame.get('detections') or [])
 return [item for item in detections if isinstance(item,dict)]
def public_detection(item,width=0,height=0):
 label=str(item.get('label','')).strip()[:80]
 if not label:return None
 box=item.get('boxNormalized')
 if not isinstance(box,(list,tuple)) or len(box)!=4:
  box=item.get('box')
  if not isinstance(box,(list,tuple)) or len(box)!=4:return None
  if width>0 and height>0:box=[box[0]/width,box[1]/height,box[2]/width,box[3]/height]
  elif any(type(value) not in (int,float) or not 0<=value<=1 for value in box):return None
 try:box=[float(value) for value in box]
 except (TypeError,ValueError,OverflowError):return None
 if not all(math.isfinite(value) for value in box):return None
 box=[max(0.0,min(1.0,value)) for value in box]
 if box[2]<=box[0] or box[3]<=box[1]:return None
 result={'label':label,'boxNormalized':[round(value,6) for value in box]}
 signature=item.get('signature')
 if type(signature) is int and 1<=signature<=7:result['signature']=signature
 try:
  confidence=float(item.get('confidence'))
  if math.isfinite(confidence):result['confidence']=round(max(0.0,min(1.0,confidence)),3)
 except (TypeError,ValueError,OverflowError):pass
 return result
def save_pixy_analysis(db,camera,media_id,payload,updated_epoch=None):
 """Store Pixy color-component rectangles as separate, revision-bound metadata."""
 if not isinstance(payload,dict) or payload.get('complete') is not True:
  raise ValueError('A complete Pixy analysis payload is required')
 row=db.execute('SELECT camera,id,kind,name,bytes,mtime,sha FROM files WHERE camera=? AND id=?',(str(camera),str(media_id))).fetchone()
 if not row:raise ValueError('The analyzed media is no longer in the library')
 if row['kind'] not in ('photos','videos'):raise ValueError('Pixy analysis can only be attached to an image or video')
 if str(payload.get('cameraId') or '')!=str(row['camera']):
  raise ValueError('Pixy detections must come from the same archived camera; cross-camera overlays require calibration')
 if (str(payload.get('sourceSha256') or '')!=str(row['sha'] or '')
     or type(payload.get('sourceBytes')) is not int or payload['sourceBytes']!=int(row['bytes'])
     or type(payload.get('sourceMtime')) is not int or payload['sourceMtime']!=int(row['mtime'])):
  raise ValueError('Pixy detections do not match the current archived media revision')
 try:width=int(payload.get('sourceWidth',0));height=int(payload.get('sourceHeight',0))
 except (TypeError,ValueError,OverflowError):width=height=0
 if width<=0 or height<=0 or width>32768 or height>32768:raise ValueError('Pixy source dimensions are invalid')
 safe={'schemaVersion':1,'complete':True,'provider':'pixy','model':'color-connected-components',
       'cameraId':str(row['camera']),'mediaKind':str(row['kind']),
       'sourceWidth':width,'sourceHeight':height}
 def normalized(item):
  if not isinstance(item,dict):return None
  source=dict(item)
  signature=source.get('signature')
  if not str(source.get('label','')).strip() and type(signature) is int and 1<=signature<=7:
   source['label']='Signature '+str(signature)
  if not isinstance(source.get('boxNormalized'),(list,tuple)):
   try:
    cx,cy,bw,bh=[float(value) for value in source.get('box',[])]
    source['box']=[cx-bw/2,cy-bh/2,cx+bw/2,cy+bh/2]
   except (TypeError,ValueError,OverflowError):return None
  result=public_detection(source,width,height)
  if result:
   signature=item.get('signature')
   if type(signature) is int and 1<=signature<=7:result['signature']=signature
  return result
 if row['kind']=='videos':
  frames=[]
  for frame in (payload.get('frames') or [])[:64]:
   if not isinstance(frame,dict):continue
   try:offset=float(frame.get('offsetSeconds',0))
   except (TypeError,ValueError,OverflowError):continue
   if not math.isfinite(offset) or offset<0:continue
   frames.append({'offsetSeconds':round(offset,3),'detections':[box for item in (frame.get('detections') or [])[:100] for box in [normalized(item)] if box]})
  safe['frames']=frames
 else:
  safe['detections']=[box for item in (payload.get('detections') or [])[:100] for box in [normalized(item)] if box]
 detections=(safe.get('detections',[]) if row['kind']=='photos' else
             [box for frame in safe['frames'] for box in frame['detections']])
 safe['labels']=sorted({str(item.get('label','')).strip().lower() for item in detections if str(item.get('label','')).strip()})
 safe=analysis_sampling.compact_video_analysis(safe)
 safe.update({'mediaId':str(row['id']),'sourceSha256':str(row['sha']),
              'sourceBytes':int(row['bytes']),'sourceMtime':int(row['mtime'])})
 db.execute('INSERT OR REPLACE INTO media_source_analysis VALUES(?,?,?,?,?,?,?,?)',
            (row['camera'],row['id'],'pixy',row['sha'],row['bytes'],row['mtime'],
             json.dumps(safe,separators=(',',':')),float(updated_epoch if updated_epoch is not None else time.time())))
 return safe
def public_analysis_boxes(row,analysis,max_frames=8,orientation=None):
 if not isinstance(analysis,dict):return [],[]
 analysis=analysis_sampling.compact_video_analysis(analysis)
 if analysis.get('coordinateSpace')=='display':orientation=None
 if row['kind']=='videos':
  frames=[]
  for frame in (analysis.get('frames') or [])[:max_frames]:
   if not isinstance(frame,dict):continue
   try:offset=float(frame.get('offsetSeconds',0))
   except (TypeError,ValueError,OverflowError):continue
   if not math.isfinite(offset) or offset<0:continue
   try:width=float(frame.get('sourceWidth') or 0);height=float(frame.get('sourceHeight') or 0)
   except (TypeError,ValueError,OverflowError):width=height=0
   if not math.isfinite(width) or not math.isfinite(height):width=height=0
   detections=[box for item in (frame.get('detections') or [])[:100]
               if isinstance(item,dict) for box in [public_detection(item,width,height)] if box]
   detections=oriented_boxes(detections,orientation,width,height)
   if detections:frames.append({'offsetSeconds':round(offset,3),'detections':detections})
  return [],frames
 try:width=float(analysis.get('sourceWidth') or 0);height=float(analysis.get('sourceHeight') or 0)
 except (TypeError,ValueError,OverflowError):width=height=0
 if not math.isfinite(width) or not math.isfinite(height):width=height=0
 detections=[box for item in (analysis.get('detections') or [])[:100]
             if isinstance(item,dict) for box in [public_detection(item,width,height)] if box]
 return oriented_boxes(detections,orientation,width,height),[]

def oriented_boxes(detections,orientation,width=0,height=0):
 if not orientation or not orientation.get('available'):return detections
 result=[]
 for detection in detections:
  box=media_orientation.box(detection['boxNormalized'],orientation,width,height)
  if box:result.append(dict(detection,boxNormalized=box))
 return result
def public_source_boxes(row,analysis,orientation=None):
 """Expose the same normalized coordinate convention for non-Coral providers."""
 if not isinstance(analysis,dict):return [],[]
 return public_analysis_boxes(row,analysis,max_frames=64,orientation=orientation)
def item_metadata(db,row,root=None,include_legacy=True,minimum_confidence=.45):
 name=row['name'];base=re.sub(r'\.[^.]+$','',name);meta={};analysis=stored_analysis(db,row)
 orientation=item_orientation(db,row,root)
 if include_legacy and row['kind']=='photos' and name.lower().endswith(('.jpg','.jpeg')):
  meta=read_sidecar(db,row,base+'.json',root)
  # Older Coral deployments wrote one JSON analysis sidecar per event. Read it
  # as a compatibility source until the indexed media-analysis record exists.
  if not analysis:
   for sidecar in (base+'.companion.analysis.json',base+'.analysis.json'):
    analysis=read_sidecar(db,row,sidecar,root)
    if analysis:break
 if not isinstance(meta,dict):meta={}
 if not isinstance(analysis,dict):analysis={}
 analysis=analysis_sampling.compact_video_analysis(detection_quality.filtered(analysis,minimum_confidence))
 labels=[]
 for item in analysis_detections(analysis):
  label=str(item.get('label','')).strip().lower()
  if label and label not in labels:labels.append(label)
 capture='photo'
 trigger=str(meta.get('trigger','') or '').lower()
 if row['kind']=='videos':
  capture='motion video' if name.startswith('motion-') else 'continuous video' if name.startswith('dvr-') else 'manual video' if name.startswith('manual-') else 'video'
 elif 'motion' in trigger:capture='motion image'
 elif 'scheduled' in trigger or 'periodic' in trigger:capture='interval image'
 detections=analysis_detections(analysis)
 boxes,frames=public_analysis_boxes(row,analysis,max_frames=64,orientation=orientation)
 providers={}
 if analysis:providers['coral']={'name':'Coral','complete':bool(analysis.get('complete',True)),'detections':boxes,'frames':frames,'sampling':analysis.get('sampling',{})}
 pixy=analysis_sampling.compact_video_analysis(stored_source_analysis(db,row,'pixy'))
 if pixy:
  pixy_boxes,pixy_frames=public_source_boxes(row,pixy,orientation)
  providers['pixy']={'name':'Pixy','complete':True,'detections':pixy_boxes,'frames':pixy_frames,'sampling':pixy.get('sampling',{})}
 quality=analysis.get('quality') or {}
 return {'cameraLabel':meta.get('cameraLabel') or row['camera'],'trigger':meta.get('trigger') or capture,'captureType':capture,'motionPercent':meta.get('motionPercent'),'labels':labels,'analyzed':bool(analysis.get('complete',True)) and bool(analysis),'analysisFrames':analysis.get('sampling',{}).get('sampledFrames',len(analysis.get('frames') or [])) if isinstance(analysis,dict) else 0,'detectionCount':len(detections),'detections':boxes,'frames':frames,'analysisSources':providers,'orientation':orientation,'analysisQuality':{'rejected':quality.get('rejected',0),'reasons':quality.get('reasons',[]),'minimumConfidence':minimum_confidence,'confidenceMax':quality.get('confidence',0),'model':analysis.get('model',''),'version':analysis.get('analysisVersion',1),'sampling':analysis.get('sampling',{})}}
def search_text(row,metadata):
 date=datetime.fromtimestamp(float(row['epoch']),timezone.utc).strftime('%Y-%m-%d %H:%M %A')
 parts=[row['camera'],row['name'],row['kind'],date,metadata.get('cameraLabel',''),metadata.get('trigger',''),metadata.get('captureType',''),*(metadata.get('labels') or [])]
 return ' '.join(str(part).lower() for part in parts if part)
# These are Coral/COCO label families users commonly search for. Keep the
# aliases aligned between the SQL candidate prefilter and smart_match below.
LABEL_ALIASES={
 'vehicle':('car','truck','bus','motorcycle','bicycle','van','vehicle'),
 'person':('person','people','human'),
}
LABEL_ALIAS_LOOKUP={alias:aliases for aliases in LABEL_ALIASES.values() for alias in aliases}
def label_search_groups(query,tag=''):
 groups=[]
 for term in re.split(r'\s+',query.lower().strip()):
  aliases=LABEL_ALIAS_LOOKUP.get(term)
  if aliases and aliases not in groups:groups.append(aliases)
 normalized=tag.lower().strip()
 aliases=LABEL_ALIAS_LOOKUP.get(normalized)
 if aliases and aliases not in groups:groups.append(aliases)
 return groups
def semantic_search_rows(db,where,args,query='',tag='',smart=''):
 """Return all catalog rows with matching, source-valid object metadata.

 The regular listing is intentionally small, but object-label search must not
 be limited to the newest page: a matching vehicle/person may be much older.
 Prefilter via the compact metadata table, then validate source signatures in
 SQL and let smart_match enforce exact labels and all remaining filters.
 """
 groups=label_search_groups(query,tag)
 if not groups and smart!='analyzed':return None
 clauses=[];params=[]
 if groups:
  for group in groups:
   clauses.append('('+' OR '.join('lower(a.payload) LIKE ?' for _ in group)+')')
   params.extend('%'+label+'%' for label in group)
 elif smart=='analyzed':
  clauses.append("(a.payload LIKE '%complete%' OR a.payload LIKE '%detections%' OR a.payload LIKE '%frames%')")
 catalog_where=re.sub(r'(?<![\w.])(kind|name|camera|epoch)(?=\s*(?:=|LIKE|>=|<=))',r'f.\1',where)
 sql=("SELECT f.camera,f.id,f.name,f.kind,f.bytes,f.mtime,f.epoch,f.path,f.sha "
      "FROM files f WHERE "+catalog_where+
      " AND EXISTS (SELECT 1 FROM media_analysis a WHERE a.camera=f.camera AND a.id=f.id "
      "AND a.source_sha=f.sha AND a.source_bytes=f.bytes AND a.source_mtime=f.mtime AND "+' AND '.join(clauses)+') '
      "ORDER BY f.epoch DESC")
 return db.execute(sql,args+params).fetchall()
def smart_match(row,metadata,query='',tag='',smart=''):
 text=search_text(row,metadata)
 terms=[term for term in re.split(r'\s+',query.lower().strip()) if term]
 for term in terms:
  checks=LABEL_ALIAS_LOOKUP.get(term,[term])
  if not any(check in text for check in checks):return False
 if tag:
  labels=[str(label).lower() for label in metadata.get('labels') or []]
  checks=LABEL_ALIAS_LOOKUP.get(tag.lower().strip(),(tag.lower().strip(),))
  if not any(check in labels or check in text for check in checks):return False
 if smart=='analyzed' and not metadata.get('analyzed'):return False
 if smart=='motion' and 'motion' not in text:return False
 if smart=='video-motion' and metadata.get('captureType')!='motion video':return False
 if smart=='video-continuous' and metadata.get('captureType')!='continuous video':return False
 return True
def decorate_item(db,row,root=None,include_legacy=True,minimum_confidence=.45):
 item=basic_item(row);item.update(item_metadata(db,row,root,include_legacy,minimum_confidence))
 return item
def decorate_items(db,rows,include_legacy=False,minimum_confidence=.45):
 rows=list(rows)
 if not include_legacy:return [decorate_item(db,row,include_legacy=False,minimum_confidence=minimum_confidence) for row in rows]
 if CFG.get('central'):
  try:
   with external(require_reserve=False) as archive_root:
    return [decorate_item(db,row,archive_root,True) for row in rows]
  except (OSError,ValueError,TypeError):
   # Stored catalog metadata remains available even if the archive is temporarily
   # unavailable; don't reopen/check the mount once per result row.
   return [decorate_item(db,row,include_legacy=False) for row in rows]
 return [decorate_item(db,row,include_legacy=True) for row in rows]
def basic_item(row):
 item=dict(row);name=item.get('name','')
 if item.get('kind')=='videos':capture='motion video' if name.startswith('motion-') else 'continuous video' if name.startswith('dvr-') else 'manual video' if name.startswith('manual-') else 'video'
 else: capture='photo'
 item.update(cameraLabel=item.get('camera'),trigger=capture,captureType=capture,labels=[],analyzed=False)
 return item
def _playback_video_codec(source):
 try:
  result=subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=codec_name','-of','default=noprint_wrappers=1:nokey=1',str(source)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=8)
  return result.stdout.strip().lower() if result.returncode==0 else ''
 except (OSError,subprocess.SubprocessError):return ''
def _playback_remux_command(source,temp):
 # Camera recordings are H.264 in Matroska. Remuxing preserves every encoded
 # frame and is dramatically cheaper than decoding and re-encoding on playback.
 return ['ffmpeg','-hide_banner','-loglevel','error','-y','-i',str(source),'-map','0:v:0','-an','-c:v','copy','-tag:v','avc1','-movflags','+faststart','-f','mp4',str(temp)]
def _playback_transcode_command(source,temp):
 # Non-H.264 legacy media still gets a browser-safe derivative, but only one
 # lower-priority, two-thread conversion may run at once on the archive host.
 nice=shutil.which('nice');prefix=[nice,'-n','10'] if nice else []
 return prefix+['ffmpeg','-hide_banner','-loglevel','error','-y','-i',str(source),'-map','0:v:0','-an','-vf','scale=960:-2,format=yuv420p','-c:v','libx264','-threads','2','-profile:v','baseline','-level','3.1','-preset','veryfast','-crf','24','-movflags','+faststart','-f','mp4',str(temp)]
def _oriented_video_command(source,temp,profile,budget):
 nice=shutil.which('nice');prefix=[nice,'-n','15'] if nice else []
 return prefix+['ffmpeg','-hide_banner','-loglevel','error','-y','-i',str(source),
  '-map','0:v:0','-map','0:a?','-vf',media_orientation.video_filters(profile),
  '-c:v','libx264','-threads','2','-filter_threads','1','-preset','ultrafast','-crf','18',
  '-vsync','0','-c:a','aac','-b:a','128k','-map_metadata','-1','-metadata:s:v:0','rotate=0',
  '-fs',str(budget),'-movflags','+faststart','-f','mp4',str(temp)]

def prepare_playback_video(source,temp,orientation=None):
 codec=_playback_video_codec(source)
 if codec=='mjpeg' or orientation and orientation.get('available') and media_orientation.active(orientation):
  # Offline derivative ONLY: no transform/re-encode in the live recording path.
  free=shutil.disk_usage(temp.parent).free;reserve=max(2*1024**3,int(CFG.get('minimumLocalFreeBytes',2*1024**3)))
  budget=min(MAX_FILE,free-reserve)
  if budget<max(16*1024**2,source.stat().st_size):raise OSError('Insufficient space for an oriented video; original retained')
  profile=orientation if orientation and orientation.get('available') else dict(cameraRotation=0,mirrorHorizontal=False,mirrorVertical=False)
  try:
   result=subprocess.run(_oriented_video_command(source,temp,media_orientation.normalize(profile),budget),stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=300)
   if result.returncode or not temp.is_file() or temp.stat().st_size<=0:raise OSError('Oriented video unavailable')
   # -fs can end cleanly on a short clip. Never serve it as a complete recording.
   def duration(path):
    p=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(path)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=8)
    return float(p.stdout.strip()) if p.returncode==0 else 0
   before,after=duration(source),duration(temp)
   if before<=0 or abs(before-after)>max(.15,before*.002):raise OSError('Oriented export was incomplete; original retained')
   return
  except BaseException:
   temp.unlink(missing_ok=True);raise
 attempts=[(_playback_remux_command(source,temp),60)] if codec=='h264' else []
 attempts.append((_playback_transcode_command(source,temp),300))
 for command,timeout in attempts:
  temp.unlink(missing_ok=True)
  try:result=subprocess.run(command,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=timeout)
  except (OSError,subprocess.SubprocessError):result=None
  if result is not None and result.returncode==0 and temp.is_file() and temp.stat().st_size>0:return
 temp.unlink(missing_ok=True)
 raise OSError('Playable video unavailable')
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def json(self,data,status=200):
  body=json.dumps(data).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
 def file(self,path,download=False,verify=False,content_type=None,download_name=None):
  if path.is_symlink():raise OSError('Unsafe file')
  self.connection.settimeout(20)
  with path.open('rb') as f:
   size=os.fstat(f.fileno()).st_size
   if not 0<size<=MAX_FILE:raise OSError('Unsafe size')
   checksum=digest(path) if verify else None
   types={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.json':'application/json','.mp4':'video/mp4','.m4v':'video/mp4','.webm':'video/webm','.mkv':'video/x-matroska','.avi':'video/x-msvideo'}
   ctype=content_type or types.get(path.suffix.lower(),'application/octet-stream')
   start=0;end=size-1;status=200
   range_header=self.headers.get('Range','')
   if range_header.startswith('bytes=') and not download:
    first,last=range_header[6:].split('-',1)
    if first:
     start=max(0,min(int(first),size-1))
     end=max(start,min(int(last),size-1)) if last else size-1
     status=206
   self.send_response(status)
   self.send_header('Content-Type',ctype);self.send_header('Accept-Ranges','bytes');self.send_header('Content-Length',str(end-start+1))
   if status==206:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
   if verify:self.send_header('X-Content-SHA256',checksum)
   if download:self.send_header('Content-Disposition','attachment; filename="'+(download_name or path.name)+'"')
   self.end_headers()
   f.seek(start);remaining=end-start+1
   while remaining>0:
    chunk=f.read(min(256*1024,remaining))
    if not chunk:break
    self.wfile.write(chunk);remaining-=len(chunk)
 def indexed_row(self,q):
  with database() as db:
   return db.execute('SELECT * FROM files WHERE camera=? AND id=?',(q.get('camera',[''])[0],q.get('id',[''])[0])).fetchone()
 def indexed_path(self,row):
  rel=Path(row['path'])
  if rel.is_absolute() or '..' in rel.parts:raise OSError('Unsafe indexed path')
  candidates=[]
  try:
   with external() as root:
    candidates.append(root/rel)
  except OSError:
   pass
  mount=Path(CFG.get('mount','/srv/camera-dvr'))
  candidates.append(mount/'camera-library'/rel)
  if row['camera']==CFG.get('camera'):
   local=safe_source(row['kind'],row['name'])
   if local:candidates.append(local)
  for path in candidates:
   try:
    if path and path.exists() and path.is_file() and not path.is_symlink():
     return path
   except OSError:
    pass
  raise OSError('Indexed media is not locally available yet')
 def media_lock(self,key):
  with MEDIA_LOCKS_GUARD:return MEDIA_LOCKS.setdefault(key,threading.Lock())
 def orientation(self,row):
  with database() as db:return item_orientation(db,row)
 def orientation_key(self,row,profile):
  return row['id']+'.'+media_orientation.signature({'profile':profile,'sha':row['sha'],'bytes':row['bytes'],'mtime':row['mtime']})
 def oriented_photo(self,row):
  profile=self.orientation(row);source=self.indexed_path(row)
  if not profile.get('available') or not media_orientation.active(profile):return source
  key=self.orientation_key(row,profile)
  with self.media_lock('photo:'+key),THUMB_WORKERS:
   PLAY_CACHE.mkdir(mode=0o750,parents=True,exist_ok=True)
   target=PLAY_CACHE/(key+'.jpg');temp=PLAY_CACHE/(key+'.tmp.jpg')
   if target.is_symlink() or temp.is_symlink():raise OSError('Unsafe orientation cache')
   if not target.exists():
    if _capture_space_available(PLAY_CACHE) is not True:raise OSError('Orientation cache is full; original retained')
    try:media_orientation.image(source,temp,profile);os.replace(temp,target)
    finally:temp.unlink(missing_ok=True)
   return target
 def video_thumb(self,row):
  if row['kind']!='videos':raise OSError('Not a video')
  profile=self.orientation(row);key=self.orientation_key(row,profile)
  lock=self.media_lock('thumb:'+key)
  with lock,THUMB_WORKERS:
   source=self.indexed_path(row);THUMB_CACHE.mkdir(mode=0o750,parents=True,exist_ok=True)
   target=THUMB_CACHE/(key+'.jpg');tmp=THUMB_CACHE/(key+'.tmp.jpg')
   vf=(media_orientation.video_filters(profile)+',' if profile.get('available') and media_orientation.active(profile) else '')+'scale=640:-2'
   if not target.exists() or target.stat().st_mtime_ns < source.stat().st_mtime_ns:
    cmd=['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-threads','1','-filter_threads','1','-ss','1','-i',str(source),'-frames:v','1','-vf',vf,'-threads','1','-q:v','4',str(tmp)]
    result=subprocess.run(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=35)
    if result.returncode!=0 or not tmp.exists() or tmp.stat().st_size==0:
     cmd=['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-threads','1','-filter_threads','1','-i',str(source),'-frames:v','1','-vf',vf,'-threads','1','-q:v','4',str(tmp)]
     result=subprocess.run(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=35)
    if result.returncode!=0 or not tmp.exists() or tmp.stat().st_size==0:raise OSError('Thumbnail unavailable')
    os.replace(tmp,target)
   return target
 def video_cache(self,row):
  if row['kind']!='videos':raise OSError('Not a video')
  profile=self.orientation(row);key=self.orientation_key(row,profile)
  source=self.indexed_path(row);PLAY_CACHE.mkdir(mode=0o750,parents=True,exist_ok=True)
  target=PLAY_CACHE/(key+'.mp4');tmp=PLAY_CACHE/(key+'.tmp.mp4')
  if target.is_symlink() or tmp.is_symlink():raise OSError('Unsafe playback cache')
  return profile,key,source,target,tmp
 def playable_video(self,row,on_start=None):
  profile,key,source,target,tmp=self.video_cache(row)
  # A ready clip must not wait behind a different, slow orientation conversion.
  def ready():return target.is_file() and target.stat().st_size>0 and target.stat().st_mtime_ns>=source.stat().st_mtime_ns
  if ready():return target
  lock=self.media_lock('play:'+key)
  with lock,PLAY_WORKERS:
   if not ready():
    if on_start:on_start()
    try:prepare_playback_video(source,tmp,profile);os.replace(tmp,target)
    finally:tmp.unlink(missing_ok=True)
   return target
 def playback_status(self,row,start=True):
  _,key,source,target,_=self.video_cache(row)
  if target.is_file() and target.stat().st_size>0 and target.stat().st_mtime_ns>=source.stat().st_mtime_ns:return {'state':'ready'},200
  now=time.monotonic()
  with PLAY_JOBS_LOCK:
   for old,job in list(PLAY_JOBS.items()):
    if job['state'] not in ('queued','preparing') and now-job['updated']>300:PLAY_JOBS.pop(old,None)
   job=PLAY_JOBS.get(key)
   if job and (job['state'] in ('queued','preparing') or job['state']=='error' and now-job['updated']<15):
    return {'state':job['state'],'message':job.get('message',''),'retryAfter':1},503 if job['state']=='error' else 202
   if not start:return {'state':'idle'},200
   if sum(j['state'] in ('queued','preparing') for j in PLAY_JOBS.values())>=MAX_PLAY_JOBS:
    return {'state':'busy','message':'Video preparation is busy. Try again shortly; your recording is safely stored.','retryAfter':3},429
   PLAY_JOBS[key]={'state':'queued','updated':now}
  def update(state,message=''):
   with PLAY_JOBS_LOCK:PLAY_JOBS[key]={'state':state,'updated':time.monotonic(),'message':message}
  def prepare():
   try:self.playable_video(dict(row),lambda:update('preparing'));update('ready')
   except Exception:update('error','Video preparation failed. Please retry shortly; your recording is safely stored and unchanged.')
  threading.Thread(target=prepare,daemon=True,name='library-video-prepare').start()
  return {'state':'queued','retryAfter':1},202
 def do_GET(self):
  parsed=urllib.parse.urlsplit(self.path);q=urllib.parse.parse_qs(parsed.query)
  prefix=CFG.get('publicPath','')
  if prefix:
   if not parsed.path.startswith(prefix + '/'):
    return self.json({'error':'Not found'},404)
   parsed=parsed._replace(path=parsed.path[len(prefix):] or '/')
  try:
   if parsed.path=='/status':return self.json(status())
   if parsed.path=='/recording':return self.json(recording_status())
   if parsed.path=='/library':return self.json(library_inventory())
   if parsed.path=='/analysis':
    if not CFG.get('central'):return self.json({'error':'Coral analysis is hosted by the central library'},404)
    try:
     with database() as db:return self.json(coral_jobs.status(db,q.get('camera',[''])[0],q.get('id',[''])[0]))
    except ValueError as error:return self.json({'error':str(error)},400)
   if parsed.path=='/coral-queue/status':
    if not CFG.get('central'):return self.json({'error':'Coral workflow controls are hosted by the central library'},404)
    try:
     from coral_workflow import status_payload
     payload=status_payload()
     inventory=library_inventory()
     payload['storage']={'drive':inventory['drive'],'indexedFiles':inventory['totalFiles'],
                         'indexedBytes':inventory['totalBytes'],
                         'path':str(Path(CFG['mount'])/'camera-library')}
     payload['retention']=retention_status()
     return self.json(payload)
    except Exception:return self.json({'error':'Coral workflow status is temporarily unavailable'},503)
   if parsed.path=='/library/purge-status':
    with PURGE_STATE_LOCK:data=dict(PURGE_STATE)
    if q.get('job',[''])[0] and data.get('id')!=q['job'][0]:return self.json({'error':'Cleanup job not found'},404)
    return self.json(data)
   if parsed.path=='/discovery':return self.json(camera_pages(force=q.get('rescan',['0'])[0]=='1'))
   if parsed.path=='/discovery/view-settings':return self.json(camera_view_settings(q.get('node',[''])[0],q.get('cameraId',[''])[0]))
   if parsed.path=='/discovery/controls':return self.json(camera_control_state(q.get('node',[''])[0],q.get('cameraId',[''])[0]))
   if parsed.path=='/discovery/live-settings':return self.json(camera_live_settings(q.get('node',[''])[0],q.get('cameraId',[''])[0]))
   if parsed.path in ('/manifest','/storage/manifest'):return self.json(manifest(q.get('cursor',[''])[0],recent=q.get('recent',['0'])[0]=='1'))
   if parsed.path in ('/export','/storage/export'):
    with LOCK:item=FILES.get(q.get('id',[''])[0])
    if not item:return self.json({'error':'Source not available yet; retry'},404)
    path=safe_source(item['kind'],item['name']);s=path.stat()
    if s.st_mtime_ns!=item['mtime'] or s.st_size!=item['bytes']:return self.json({'error':'Source updated; retry after refresh'},409)
    return self.file(path,verify=True)
   if not CFG.get('central'):return self.json({'error':'Central library lives on Pi 4'},404)
   if parsed.path=='/list':
    media_id=q.get('id',[''])[0]
    if media_id:
     camera=q.get('camera',[''])[0]
     if not re.fullmatch(r'[a-f0-9]{64}',media_id) or not re.fullmatch(r'[a-z0-9_-]{1,40}',camera):return self.json({'error':'Invalid media identity'},400)
     # Opening ONE overlay must never scan the entire analyzed archive. Use
     # the catalog primary key and keep all source-revision checks intact.
     with database() as db:
      row=db.execute('SELECT * FROM files WHERE camera=? AND id=?',(camera,media_id)).fetchone()
      visible=row and ((row['kind']=='photos' and row['name'].lower().endswith(('.jpg','.jpeg'))) or (row['kind']=='videos' and row['name'].lower().endswith(('.mp4','.mkv','.webm','.avi'))))
      try:minimum=max(.45,library_query.number(q.get('confidence',['45'])[0],'confidence',45,100)/100)
      except ValueError as error:return self.json({'error':str(error)},400)
      items=[decorate_item(db,row,include_legacy=True,minimum_confidence=minimum)] if visible else []
     return self.json({'items':items,'total':len(items),'offset':0,'exact':True})
    with database() as db:
     try:rows,result=library_query.search(db,q)
     except ValueError as error:return self.json({'error':str(error)},400)
     items=decorate_items(db,rows,include_legacy=False,minimum_confidence=result['minimumConfidence'])
     person_alerts.decorate(db,items,result,q)
    return self.json(dict(result,items=items,analysisCapabilities={'model':'SSD MobileNet V2 Â· COCO','deer':False,'note':'Object search uses model predictions, not visual understanding. This model has no deer class. Wildlife searches include its supported animal classes; unrecognized animals may have no tag.'}))
   if parsed.path=='/thumbnail':
    row=self.indexed_row(q)
    if not row:return self.json({'error':'Not indexed'},404)
    if row['kind']=='photos':return self.file(self.oriented_photo(row),content_type='image/jpeg')
    return self.file(self.video_thumb(row),content_type='image/jpeg')
   if parsed.path=='/play':
    row=self.indexed_row(q)
    if not row:return self.json({'error':'Not indexed'},404)
    if row['kind']!='videos':return self.file(self.oriented_photo(row),q.get('download',['0'])[0]=='1',download_name=row['name'])
    if q.get('prepare',['0'])[0]=='1' or q.get('status',['0'])[0]=='1':
     payload,status_code=self.playback_status(row,start=q.get('status',['0'])[0]!='1');return self.json(payload,status_code)
    playable=self.playable_video(row)
    return self.file(playable,q.get('download',['0'])[0]=='1',content_type='video/mp4',download_name=Path(row['name']).stem+'.mp4')
   if parsed.path=='/media':
    row=self.indexed_row(q)
    if not row:return self.json({'error':'Not indexed'},404)
    try:
     return self.file(self.indexed_path(row),q.get('download',['0'])[0]=='1')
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
  parsed=urllib.parse.urlsplit(self.path);prefix=CFG.get('publicPath','')
  analysis_path=(prefix or '')+'/analysis'
  if parsed.path==analysis_path:
   if not CFG.get('central'):return self.json({'error':'Coral analysis is hosted by the central library'},404)
   if not _same_site_json_request(self.headers):return self.json({'error':'Same-site JSON required'},403)
   try:
    length=int(self.headers.get('Content-Length','0'))
    if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json' or not 1<=length<=2048:return self.json({'error':'Expected a small JSON request'},415)
    data=json.loads(self.rfile.read(length))
    if not isinstance(data,dict) or set(data)!={'camera','id'}:raise ValueError('Select one library photo or video')
    with external():
     with database() as db:return self.json(coral_jobs.request(db,data.get('camera'),data.get('id')),202)
   except coral_jobs.QueueFull as error:return self.json({'error':str(error)},429)
   except (ValueError,TypeError) as error:return self.json({'error':str(error)},400)
   except Exception:return self.json({'error':'Coral requests are temporarily unavailable. Original media and detections are preserved.'},503)
  if prefix:
   if not parsed.path.startswith(prefix+'/'):return self.json({'error':'Not found'},404)
   parsed=parsed._replace(path=parsed.path[len(prefix):] or '/')
   if parsed.path not in ('/recording','/manual-recording','/capture','/discovery/select','/discovery/view-settings','/discovery/controls','/discovery/live-settings','/library/purge','/coral-queue/settings','/coral-queue/retention/settings','/coral-queue/retention/run'):return self.json({'error':'Not found'},404)
  try:
   length=int(self.headers.get('Content-Length','0'))
   if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json' or not 1<=length<=2048:return self.json({'error':'Expected a small JSON request'},415)
   data=json.loads(self.rfile.read(length))
   if parsed.path in ('/manual-recording','/capture') and not _same_site_json_request(self.headers):return self.json({'error':'Same-site JSON required'},403)
   if parsed.path=='/capture':
    if not CFG.get('central'):return self.json({'error':'Camera capture controls are hosted by the central library'},404)
    return self.json(capture_camera_photo(data.get('node'),data.get('cameraId')))
   if parsed.path=='/manual-recording':
    if data.get('node') and data.get('cameraId'):
     return self.json(set_manual_camera_recording(data.get('node'),data.get('cameraId'),data.get('action'),data.get('segmentMinutes',3)))
    return self.json(set_manual_recording(data.get('camera'),data.get('action'),data.get('segmentMinutes',3)))
   if parsed.path=='/coral-queue/settings':
    if not CFG.get('central'):return self.json({'error':'Coral workflow controls are hosted by the central library'},404)
    if not _same_site_json_request(self.headers):return self.json({'error':'Same-site JSON required'},403)
    try:
     from coral_workflow import save_settings
     return self.json({'settings':save_settings(data)})
    except ValueError as error:return self.json({'error':str(error)},400)
   if parsed.path=='/coral-queue/retention/settings':
    if not CFG.get('central'):return self.json({'error':'DVR archive retention is hosted by the central library'},404)
    if not _same_site_json_request(self.headers):return self.json({'error':'Same-site JSON required'},403)
    try:return self.json({'settings':archive_retention.save_settings(data,RETENTION_CONFIG)})
    except ValueError as error:return self.json({'error':str(error)},400)
   if parsed.path=='/coral-queue/retention/run':
    if not CFG.get('central'):return self.json({'error':'DVR archive retention is hosted by the central library'},404)
    if not _same_site_json_request(self.headers):return self.json({'error':'Same-site JSON required'},403)
    confirmed=data.get('confirmed')
    if not isinstance(confirmed,bool):return self.json({'error':'confirmed must be true or false'},400)
    try:return self.json(start_archive_retention(confirmed=confirmed),202)
    except ValueError as error:return self.json({'error':str(error)},400)
    except RuntimeError as error:return self.json({'error':str(error)},409)
   if parsed.path=='/library/purge':
    include_pipeline=data.get('includePipeline',False)
    if not isinstance(include_pipeline,bool):return self.json({'error':'includePipeline must be true or false'},400)
    try:return self.json(start_library_purge(str(data.get('camera','')),str(data.get('confirm','')),include_pipeline),202)
    except ValueError as error:return self.json({'error':str(error)},400)
    except RuntimeError as error:return self.json({'error':str(error)},409)
   if parsed.path=='/discovery/select':return self.json(select_camera_page(data.get('node'),data.get('cameraId')))
   if parsed.path=='/discovery/view-settings':return self.json(camera_view_settings(data.get('node'),data.get('cameraId'),data))
   if parsed.path=='/discovery/live-settings':
    if not _same_site_json_request(self.headers):return self.json({'error':'Same-site JSON required'},403)
    return self.json(camera_live_settings(data.get('node'),data.get('cameraId'),data))
   if parsed.path=='/discovery/controls':
    if not _same_site_json_request(self.headers):return self.json({'error':'Same-site JSON required'},403)
    return self.json(camera_control_command(data.get('node'),data.get('cameraId'),data))
   return self.json(set_recording(data.get('camera'),data.get('kind'),data.get('enabled'),data.get('settings')))
  except CameraControlError as error:return self.json({'error':str(error)},error.status)
  except ValueError as error:return self.json({'error':str(error)},400)
  except (TypeError,UnicodeError):return self.json({'error':'Invalid request'},400)
  except Exception as error:
   if parsed.path=='/discovery/controls':return self.json({'error':'Camera controls unavailable: '+str(error)[:160]},503)
   if parsed.path in ('/capture','/manual-recording'):return self.json({'error':str(error)[:180] or 'Camera action failed'},503)
   return self.json({'error':'Could not update DVR recording'},503)
def main():
 global CFG
 CFG=json.loads(CONFIG.read_text());validate_storage_role();BASE.mkdir(parents=True,exist_ok=True)
 if CFG.get('central'):
  person_alerts.register(globals(),list(motion_monitor.manager(globals()).events),startup=True)
 start_recorders();threading.Thread(target=scan_loop,daemon=True).start();threading.Thread(target=worker,daemon=True).start()
 if not CFG.get('readOnlySource'):threading.Thread(target=camera_discovery_loop,daemon=True,name='camera-discovery-scheduler').start()
 if CFG.get('central'):threading.Thread(target=archive_retention_scheduler,daemon=True,name='archive-retention-scheduler').start()
 ThreadingHTTPServer(('0.0.0.0',8098),Handler).serve_forever()
library_items.install(Handler,globals())
library_workload.install(Handler,globals())
library_lifecycle.install(Handler,globals())
library_locations.install(Handler,globals())
import library_space_recovery
library_space_recovery.install(Handler,globals())
import library_space_guard
library_space_guard.install(Handler,globals())
import camera_audio
camera_audio.bind(Handler,globals())
motion_monitor.bind(Handler,globals())
def install_source_readonly_guard(handler):
 # Wrap after all optional Library routes so no plugin can bypass source-only
 # posture. Camera portal Controls are hosted by a different frontend service.
 original_get=handler.do_GET;original_post=handler.do_POST
 def get(self):
  if CFG.get('readOnlySource') is True:
   path=urllib.parse.urlsplit(self.path).path;prefix=CFG.get('publicPath','')
   allowed=('/status','/manifest','/export','/storage/manifest','/storage/export')
   if path not in tuple(prefix+suffix for suffix in allowed):
    return self.json({'error':'This endpoint is a read-only camera source'},404)
  return original_get(self)
 def post(self):
  if CFG.get('readOnlySource') is True:
   self.close_connection=True
   return self.json({'error':'This endpoint is a read-only camera source'},405)
  return original_post(self)
 handler.do_GET=get;handler.do_POST=post
install_source_readonly_guard(Handler)
if __name__=='__main__':main()
