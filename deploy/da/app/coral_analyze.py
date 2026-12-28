#!/opt/tcamera-hub/coral-python/bin/python3.9
import argparse, hashlib, json, math, os, re, sqlite3, stat, subprocess, threading, time, socket
import detection_quality
import coral_jobs
import coral_media_proxy
import coral_video_batch
import media_orientation
from analysis_sampling import compact_video_analysis
from coral_health import WorkerWatchdog
from pathlib import Path, PurePosixPath
from io import BytesIO
from coral_workflow import CpuMeter, evaluate_policy, latest_motion_epoch, load_settings, analysis_queue_sql, REQUIRED_ANALYSIS_VERSION
from PIL import Image
from pycoral.adapters import common, detect
from pycoral.utils.dataset import read_label_file
from pycoral.utils.edgetpu import make_interpreter

def valid_jpeg(path):
    try:
        if path.stat().st_size < 1024: return False
        with path.open("rb") as source:
            if source.read(2) != b"\xff\xd8": return False
            source.seek(-2, 2)
            return source.read(2) == b"\xff\xd9"
    except (OSError, ValueError):
        return False

def quarantine_stale_invalid(images, directory, grace_seconds=60):
    """Preserve crashed partial writes without poisoning the analyzer forever."""
    remaining, moved = [], 0
    quarantine = directory / ".quarantine"
    for image in images:
        try:
            if time.time() - image.stat().st_mtime < grace_seconds:
                remaining.append(image); continue
            quarantine.mkdir(parents=True, exist_ok=True)
            destination = quarantine / image.name
            if destination.exists():
                destination = quarantine / f"{image.stem}-{time.time_ns()}{image.suffix}"
            os.replace(image, destination); moved += 1
        except OSError:
            remaining.append(image)
    return remaining, moved

STORAGE_CONFIG = Path(os.environ.get("CAMERA_STORAGE_CONFIG", "/etc/camera-storage.json"))
STORAGE_BASE = Path(os.environ.get("CAMERA_STORAGE_BASE", "/var/lib/camera-storage"))
CATALOG_DB = STORAGE_BASE / "catalog.sqlite"
VIDEO_SAMPLE_LIMIT = 64
ANALYSIS_VERSION = REQUIRED_ANALYSIS_VERSION

def configured_library_root(config_path=STORAGE_CONFIG):
    """Return only the verified removable archive mount, never its SD fallback."""
    try:
        config = json.loads(Path(config_path).read_text())
        mount = Path(config["mount"])
        if mount.resolve() != mount or not mount.is_mount():
            return None
        device = Path("/dev/disk/by-uuid") / str(config["uuid"])
        expected = device.stat()
        if not stat.S_ISBLK(expected.st_mode) or mount.stat().st_dev != expected.st_rdev:
            return None
        root = mount / "camera-library"
        owner = root / "owner.json"
        if root.is_symlink() or owner.is_symlink() or not owner.is_file():
            return None
        if json.loads(owner.read_text()) != {"application": "camera-library", "version": 1}:
            return None
        return root
    except (OSError, ValueError, KeyError, TypeError):
        return None

def catalog_media_path(root, row):
    """Resolve one indexed media row while rejecting traversal and symlinks."""
    camera, media_id = str(row["camera"]), str(row["id"])
    kind, name = str(row["kind"]), str(row["name"])
    relative = PurePosixPath(str(row["path"]))
    if (not re.fullmatch(r"[a-z0-9_-]{1,40}", camera)
            or not re.fullmatch(r"[a-f0-9]{64}", media_id)
            or kind not in ("photos", "videos")
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,180}", name) or ".." in name):
        return None
    if (relative.is_absolute() or ".." in relative.parts or len(relative.parts) != 4
            or relative.parts[0] != camera or relative.parts[1] != kind
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", relative.parts[2])
            or relative.parts[3] != media_id[:16] + "-" + name):
        return None
    path = root.joinpath(*relative.parts)
    try:
        if any(root.joinpath(*relative.parts[:index]).is_symlink()
               for index in range(1, len(relative.parts) + 1)):
            return None
        info = path.stat()
        if not path.is_file() or info.st_size != int(row["bytes"]):
            return None
        if time.time() - info.st_mtime < 5:
            return None
        return path
    except (OSError, ValueError, TypeError):
        return None

def video_sample_times(duration, limit=VIDEO_SAMPLE_LIMIT):
    """Choose a small, evenly spaced set of seek points over the full clip."""
    try:
        duration = max(0.0, float(duration))
    except (TypeError, ValueError, OverflowError):
        duration = 0.0
    if duration <= 0.25:
        return [0.0]
    count = min(max(1, int(limit)), max(1, math.ceil(duration * 2)))
    return [round(duration * (index + 0.5) / count, 3) for index in range(count)]

def probe_video_duration(path):
    try:
        result = subprocess.run(
            ["nice", "-n", "10", "ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=12, check=True)
        duration = float(result.stdout.strip())
        return duration if duration > 0 else 0.0
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return 0.0

def valid_jpeg_bytes(data):
    return len(data) >= 1024 and data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"

def last_video_frame_time(path, duration):
    """Read the actual final presentation timestamp after an empty tail seek."""
    if not math.isfinite(duration) or duration <= 0:return None
    command=['ffprobe','-v','error','-protocol_whitelist','file,pipe','-select_streams','v:0',
             '-read_intervals',f'{max(0,duration-2):.6f}%', '-show_packets',
             '-show_entries','packet=pts_time','-of','compact=p=0:nk=0',str(path)]
    child=None;timer=None;last=None;size=0
    try:
        child=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        timer=threading.Timer(12,child.kill);timer.daemon=True;timer.start()
        while True:
            line=child.stdout.readline(4097)
            if not line:break
            size+=len(line)
            if len(line)>4096 or size>16*1024**2:return None
            fields=dict(field.split('=',1) for field in line.strip().split('|') if '=' in field)
            for key in ('pts_time',):
                try:stamp=float(fields.get(key,'nan'))
                except (ValueError,TypeError):continue
                if math.isfinite(stamp) and 0<=stamp<duration:
                    last=stamp if last is None else max(last,stamp)
                    break
        return last if child.wait(timeout=2)==0 else None
    except (OSError,subprocess.SubprocessError,ValueError,TypeError):return None
    finally:
        if timer is not None:timer.cancel()
        if child is not None:
            if child.poll() is None:child.kill()
            child.wait(timeout=2);child.stdout.close()


def analyze_video(analyzer, path, max_frames=VIDEO_SAMPLE_LIMIT, should_pause=None, orientation=None, progress=None):
    """Analyze sparse decoded frames; only the separate catalog metadata changes."""
    duration = 0.0
    times = [0.0]
    frames, all_labels, interrupted = [], [], False
    batch = None
    eligible = coral_video_batch.eligible_proxy(path)
    try:
        duration = (coral_video_batch.probe_duration(path, should_pause=should_pause,
                    heartbeat=(lambda: progress(0, 0)) if progress else None)
                    if eligible else probe_video_duration(path))
        times = video_sample_times(duration, max_frames)
        if eligible:
            try:
                batch = coral_video_batch.extract(path, duration, times, should_pause=should_pause,
                        heartbeat=(lambda: progress(0, len(times))) if progress else None)
            except coral_video_batch.Unsupported:
                batch = None  # Validate the whole batch before emitting any inference.
        elif path and str(path).lower().endswith('.mkv'):
            import coral_jpeg_samples
            batch = coral_jpeg_samples.extract(path, duration, times, should_pause=should_pause,
                        heartbeat=(lambda: progress(0, len(times))) if progress else None)
    except coral_video_batch.Interrupted:
        interrupted = True  # Cancellation must never restart work through fallback.
    tail_checked=False;tail_offset=None
    for sample_index, offset in enumerate(times):
        if interrupted:
            break
        if progress:
            progress(len(frames), len(times))
        if should_pause and should_pause():
            interrupted = True
            break
        try:
            command=["nice", "-n", "10", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                 "-threads", "1", "-filter_threads", "1", "-ss", f"{offset:.3f}", "-i", str(path), "-frames:v", "1", "-threads", "1",
                 "-vf", "scale=960:960:force_original_aspect_ratio=decrease",
                 "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
            if batch is None:
                result = subprocess.run(command,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True)
                jpeg = result.stdout
            else:
                jpeg = batch[sample_index]
            # Low-FPS/VFR media can hold its last frame until container duration
            # even though a seek after that frame's timestamp returns no bytes.
            # Retry only that proven tail boundary, recording the actual offset.
            if not jpeg and offset>0 and duration>0:
                if not tail_checked:
                    tail_offset=last_video_frame_time(path,duration);tail_checked=True
                if tail_offset is not None and offset>tail_offset:
                    if should_pause and should_pause():interrupted=True;break
                    offset=tail_offset
                    command[command.index('-ss')+1]=f'{math.floor(offset*1e6)/1e6:.6f}'
                    result=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=20,check=True)
                    jpeg=result.stdout
            if not valid_jpeg_bytes(jpeg):
                continue
            if should_pause and should_pause():
                interrupted = True
                break
            detection = analyzer.analyze_bytes(jpeg, orientation=orientation) if orientation else analyzer.analyze_bytes(jpeg)
            frames.append({"offsetSeconds": offset, "detections": detection["detections"],
                           "sourceWidth": detection["sourceWidth"],
                           "sourceHeight": detection["sourceHeight"],
                           "rejectedDetections": detection.get("rejectedDetections",[]),
                           "inputSha256": detection.get("inputSha256", "")})
            all_labels.extend(item["label"] for item in detection["detections"])
        except (OSError, subprocess.SubprocessError):
            continue
    labels = sorted(set(str(label).strip().lower() for label in all_labels if str(label).strip()))
    return compact_video_analysis({"schemaVersion": 1, "analysisVersion": ANALYSIS_VERSION, "complete": len(frames)==len(times) and not interrupted,
            "interrupted": interrupted, "mediaKind": "video",
            "accelerator": "coral", "model": "ssd-mobilenet-v2-coco",
            "coordinateSpace": "display" if orientation else "sensor", "analyzedOrientation": orientation,
            "sampling": {"strategy": "uniform-seek-2fps-bounded", "limit": int(max_frames),
                         "sampledFrames": len(frames), "durationSeconds": round(duration, 3),
                         "maxGapSeconds": round(duration/len(times),3) if times else 0,
                         "offsetsSeconds": [frame["offsetSeconds"] for frame in frames]},
            "labels": labels, "frames": frames})

def _ensure_analysis_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS media_analysis(camera TEXT,id TEXT,source_sha TEXT,source_bytes INTEGER,source_mtime INTEGER,payload TEXT,updated_epoch REAL,PRIMARY KEY(camera,id))")

def archive_orientation(db, root, row):
    try:
        saved=db.execute('SELECT * FROM media_orientation WHERE camera=? AND id=?',(row['camera'],row['id'])).fetchone()
        if saved and (saved['source_sha'],saved['source_bytes'],saved['source_mtime'])==(row['sha'],row['bytes'],row['mtime']):
            return media_orientation.normalize(json.loads(saved['payload']))
    except (sqlite3.Error,ValueError,TypeError):
        pass
    sidecar=db.execute('SELECT camera,id,name,kind,bytes,path FROM files WHERE camera=? AND kind=? AND name=?',(row['camera'],row['kind'],Path(row['name']).stem+'.json')).fetchone()
    path=catalog_media_path(root,sidecar) if sidecar else None
    if path:
        try:return media_orientation.normalize(json.loads(path.read_text()).get('orientation'))
        except (ValueError,TypeError,OSError):pass
    return None

def _sidecar_analysis(db, root, row):
    if row["kind"] != "photos" or not str(row["name"]).lower().endswith((".jpg", ".jpeg")):
        return {}
    name = str(row["name"])
    base = re.sub(r"\.[^.]+$", "", name)
    sidecars = ([base + ".analysis.json"] if ".companion." in name else
                [base + ".analysis.json", base + ".companion.analysis.json"])
    for sidecar_name in sidecars:
        sidecar_row = db.execute(
            "SELECT camera,id,name,kind,bytes,path FROM files WHERE camera=? AND kind='photos' AND name=?",
            (row["camera"], sidecar_name)).fetchone()
        sidecar_path = catalog_media_path(root, sidecar_row) if sidecar_row else None
        if sidecar_path:
            try:
                payload = json.loads(sidecar_path.read_text())
                if isinstance(payload, dict) and isinstance(payload.get("detections"), list):
                    return payload
            except (OSError, ValueError, TypeError):
                pass
    return {}

def direct_motion_sample(root, row, catalog_path):
    # Skip only speculative transcodes while rebuilding recording headroom.
    # Existing preview requests and explicit analysis retain priority.
    if (row["camera"] != "cm5" or not row["name"].startswith("motion-cm5-")
            or not row["name"].endswith(".mkv") or not 0 < row["bytes"] <= 256 * 1024**2):
        return False
    try:
        fs = os.statvfs(root)
        return (fs.f_bavail * fs.f_frsize < 75 * 1024**3
                and coral_media_proxy.original_fallback_available(row, catalog_path))
    except OSError:
        return False


def background_delay(kind, page_size):
    """Shorter idle only for a large backlog with a cool, responsive host."""
    delay = 15.0 if kind == "videos" else 2.0
    if page_size < 32:
        return delay
    try:
        milli_c = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text())
        if 0 < milli_c < 68000 and os.getloadavg()[0] < 3.0:
            return 2.0 if kind == "videos" else 0.5
    except (OSError, ValueError, AttributeError):
        pass
    return delay


def library_candidate_page(db, queue_sql, order, scan_state=None):
    """Rotate bounded metadata windows past blocked files without hiding new work.

    Keyset paging has stable ties and does not drift when other workflows remove
    rows. Every ninth pass probes the queue head while preserving the deeper
    cursor, so new arrivals and older ready media both receive a turn.
    """
    state = scan_state if scan_state is not None else {}
    if state.get('order') != order:
        state.clear()
        state['order'] = order
    after = state.get('after')
    head_probe = bool(after) and state.get('pagesSinceHead', 0) >= 8
    if head_probe:
        after = None
        state['pagesSinceHead'] = 0
    else:
        state['pagesSinceHead'] = state.get('pagesSinceHead', 0) + 1
    priority = queue_sql['priority']
    epoch = 'COALESCE(f.epoch,0)'
    where, values = '', []
    if after:
        p, e, camera, media_id = after
        comparison = '>' if order == 'oldest' else '<'
        where = (' AND (' + priority + '> ? OR (' + priority + '=? AND (' +
                 epoch + comparison + '? OR (' + epoch + '=? AND (' +
                 'f.camera>? OR (f.camera=? AND f.id>?))))))')
        values = [p, p, e, e, camera, camera, media_id]
    sql = ("SELECT f.camera,f.id,f.name,f.kind,f.bytes,f.mtime,f.epoch,f.path,f.sha,"
           + priority + " queuePriority FROM files f LEFT JOIN media_analysis a "
           "ON a.camera=f.camera AND a.id=f.id WHERE "
           "((f.kind='photos' AND (f.name LIKE '%.jpg' OR f.name LIKE '%.jpeg') "
           "AND f.name NOT LIKE '%.receiver.jpg' AND f.name NOT LIKE '%.companion.jpg') OR "
           "(f.kind='videos' AND (f.name LIKE '%.mp4' OR f.name LIKE '%.mkv' OR "
           "f.name LIKE '%.webm' OR f.name LIKE '%.avi'))) AND " + queue_sql['pending'])
    # Recheck a small window of candidate identities by primary key. A full
    # catalog scan for every photo otherwise consumes the worker CPU budget.
    # The regular head probe still handles new arrivals every ninth pass.
    if after and not head_probe:
        window = state.get('window', [])
        if (window and state.get('windowAfter') == after
                and time.monotonic() < state.get('windowUntil', 0)):
            page = []
            for camera, media_id in window:
                fresh = db.execute(sql + where + ' AND f.camera=? AND f.id=?',
                                   values + [camera, media_id]).fetchone()
                if fresh is None:
                    break
                page.append(fresh)
            if page and (len(page) > 1 or page[0]['kind'] == 'photos'):
                first = page[0]
                state['window'] = window[1:len(page)]
                state['windowAfter'] = [first['queuePriority'], first['epoch'] or 0,
                                        first['camera'], first['id']]
                return page, True
    ordering = ' ORDER BY ' + priority + ',' + epoch + (' ASC' if order == 'oldest' else ' DESC') + ',f.camera,f.id LIMIT 128'
    rows = db.execute(sql + where + ordering, values).fetchall()
    if not rows and after:
        state.pop('after', None)
        state['pagesSinceHead'] = 0
        rows = db.execute(sql + ordering).fetchall()
    if not head_probe:
        state['window'] = [(r['camera'], r['id']) for r in rows[1:8]]
        state['windowUntil'] = time.monotonic() + 90
        if rows:
            first = rows[0]
            state['windowAfter'] = [first['queuePriority'], first['epoch'] or 0,
                                    first['camera'], first['id']]
    state['candidateCount'] = len(rows)
    return rows, not head_probe


def analyze_next_library_media(analyzer, root, catalog_path=CATALOG_DB, *,
                               order="oldest", video_sample_limit=VIDEO_SAMPLE_LIMIT,
                               should_pause=None, target=None, progress=None, retry_at=None,
                               scan_state=None, activity=None):
    """Process one unanalysed source from the archive without rewriting it."""
    if root is None or not Path(catalog_path).is_file():
        return None
    if order not in ("oldest", "newest"):
        order = "oldest"
    try:
        video_sample_limit = max(1, min(VIDEO_SAMPLE_LIMIT, int(video_sample_limit)))
    except (TypeError, ValueError, OverflowError):
        video_sample_limit = VIDEO_SAMPLE_LIMIT
    db = sqlite3.connect(str(catalog_path), timeout=10)
    db.row_factory = sqlite3.Row
    try:
        _ensure_analysis_table(db)
        db.commit()
        queue_sql = analysis_queue_sql()
        if target:
            candidates = [db.execute('SELECT * FROM files WHERE camera=? AND id=?',
                                    (target['camera'], target['id'])).fetchone()]
            advance_cursor = False
        else:
            candidates, advance_cursor = library_candidate_page(db, queue_sql, order, scan_state)
        pending_preparations = 0
        blocked_videos, scanned = 0, 0
        if activity:
            activity('scanning', currentName='', scannedCandidates=0, pendingPreparations=0, blockedReason='')
        for row in candidates:
            if target and (row is None or coral_jobs.signature(target) != coral_jobs.source_signature(row)):
                raise ValueError('Selected media changed. Refresh the library and request analysis again.')
            if should_pause and should_pause():
                if activity:
                    activity('blocked', blockedReason='Automatic analysis yielded to the workflow policy or a requested analysis.')
                return None
            scanned += 1
            if not target and advance_cursor and scan_state is not None:
                scan_state['after'] = [row['queuePriority'], row['epoch'] or 0, row['camera'], row['id']]
            revision=(row['camera'],row['id'],row['sha'],int(row['bytes']),int(row['mtime']))
            if not target and retry_at is not None:
                tick=time.monotonic()
                for key in list(retry_at):
                    if retry_at[key]<=tick:retry_at.pop(key,None)
                if retry_at.get(revision,0)>tick:continue
            source = catalog_media_path(root, row)
            if not source:
                continue
            before = source.stat()
            if row["kind"] == "photos":
                orientation=archive_orientation(db,root,row)
                if activity:
                    activity('analyzing', currentName=row['name'], scannedCandidates=scanned)
                payload = analyzer.analyze(source,orientation=orientation) if orientation else analyzer.analyze(source)
            else:
                # A not-yet-prepared video must not monopolize the head of a
                # newest-first queue while photos/cached clips are ready. Bound
                # preparation requests per pass, retaining every source/result.
                original_sampling = False
                try:
                    if target:
                        proxy = coral_media_proxy.video(row, interactive=True)
                    else:
                        # Existing exact derivatives remain usable while new
                        # automatic preview generation waits for disk headroom.
                        try:
                            proxy = coral_media_proxy.cached_video(row, source, catalog_path)
                        except coral_media_proxy.Pending:
                            if direct_motion_sample(root, row, catalog_path):
                                proxy, original_sampling = None, True
                            else:
                                if pending_preparations >= 2:
                                    raise
                                pending_preparations += 1
                                proxy = coral_media_proxy.video(row)
                except coral_media_proxy.Pending as error:
                    if target:
                        raise
                    if (getattr(error, 'working_space', False)
                            and coral_media_proxy.original_fallback_available(row, catalog_path)):
                        # No derivative job was admitted. Reuse the existing
                        # bounded sampling decoder; no full preview or media
                        # rewrite is produced and the worker's CPU cap remains.
                        proxy, original_sampling = None, True
                    else:
                        blocked_videos += 1
                        continue
                orientation=archive_orientation(db,root,row)
                phase = 'analysis-original' if original_sampling else 'analyzing'
                if activity:
                    activity(phase, currentName=row['name'], scannedCandidates=scanned,
                             pendingPreparations=pending_preparations,
                             blockedReason=('Analyzing bounded samples from the original because preview working space is low.'
                                            if original_sampling else ''))
                def sample_progress(done, total):
                    if activity:
                        activity(phase, currentName=row['name'], sampleProgress=done, sampleTotal=total)
                    if progress:
                        progress(done, total)
                payload = analyze_video(analyzer, proxy or source, video_sample_limit,
                                        should_pause=should_pause,orientation=None if proxy else orientation,progress=sample_progress)
                if proxy:
                    payload.update(coordinateSpace='display',analyzedOrientation=orientation,
                                   pixelPreparation='shared-worker-preview')
                elif original_sampling:
                    payload['pixelPreparation'] = 'bounded-original-sampling'
            after = source.stat()
            if payload.get('interrupted') or (should_pause and should_pause()):
                return None
            if (before.st_ino, before.st_dev, before.st_size, before.st_mtime_ns) != (
                    after.st_ino, after.st_dev, after.st_size, after.st_mtime_ns):
                return None
            if before.st_size != int(row["bytes"]) or not payload.get("complete", True):
                # Do one full media attempt per pass, then refresh the queue.
                # A brief exact-revision cooldown lets other files proceed;
                # incomplete results never replace existing detections.
                if not target and retry_at is not None:retry_at[revision]=time.monotonic()+30
                return None
            payload = compact_video_analysis(payload)
            detections = list(payload.get("detections") or [])
            for frame in payload.get("frames") or []:
                if isinstance(frame, dict):
                    detections.extend(frame.get("detections") or [])
            payload.setdefault("labels", sorted({
                str(item.get("label", "")).strip().lower()
                for item in detections if isinstance(item, dict) and str(item.get("label", "")).strip()
            }))
            payload.update({"schemaVersion": 1, "analysisVersion": ANALYSIS_VERSION, "complete": True,
                            "camera": row["camera"], "mediaId": row["id"],
                            "mediaKind": row["kind"], "sourceName": row["name"],
                            "sourceSha256": row["sha"], "sourceBytes": int(row["bytes"]),
                            "sourceMtime": int(row["mtime"]), "analyzedAt": int(time.time())})
            if target:
                payload['requestId'] = target['job']
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT sha,bytes,mtime,path FROM files WHERE camera=? AND id=?",
                (row["camera"], row["id"])).fetchone()
            if (not current or current["sha"] != row["sha"] or int(current["bytes"]) != int(row["bytes"])
                    or int(current["mtime"]) != int(row["mtime"]) or current["path"] != row["path"]):
                db.rollback()
                continue
            db.execute("INSERT OR REPLACE INTO media_analysis VALUES(?,?,?,?,?,?,?)",
                       (row["camera"], row["id"], row["sha"], row["bytes"], row["mtime"],
                        json.dumps(payload, separators=(",", ":")), time.time()))
            db.commit()
            if activity:
                activity('idle', currentName='', lastProgressEpoch=time.time(), blockedReason='',
                         scannedCandidates=scanned, pendingPreparations=pending_preparations)
            return {"camera": row["camera"], "id": row["id"], "kind": row["kind"],
                    "name": row["name"], "labels": payload.get("labels", []),
                    "frames": (payload.get("sampling") or {}).get("sampledFrames", len(payload.get("frames", []))),
                    "detectionFrames": len(payload.get("frames", []))}
        if activity:
            activity('blocked' if blocked_videos else 'idle', currentName='',
                     scannedCandidates=scanned, pendingPreparations=pending_preparations,
                     blockedReason=('Waiting for shared video preparation or free working space; checking later ready files.'
                                    if blocked_videos else ''))
        return None
    finally:
        db.close()


def analyze_requested_media(analyzer, root, catalog_path=CATALOG_DB, *, activity=None):
    """Run a single exact-revision request using the shared TPU interpreter."""
    db = sqlite3.connect(str(catalog_path), timeout=10)
    db.row_factory = sqlite3.Row
    try:
        job = coral_jobs.claim(db)
        if job is None:
            return None
        def progress(done, total):
            coral_jobs.update(db, job['job'], progress=done, total=total,
                              message=('Analyzing video sample %s of %s' % (done + 1, total) if total else 'Preparing video samples'))
        try:
            result = analyze_next_library_media(analyzer, root, catalog_path, target=job,
                                                video_sample_limit=VIDEO_SAMPLE_LIMIT, progress=progress, activity=activity)
            if result is None:
                raise ValueError('Media could not be read completely. Existing detections are preserved; please retry.')
            coral_jobs.update(db, job['job'], state='complete', progress=1, total=1,
                              message='Coral analysis complete. Original media unchanged.', result=result)
            return result
        except coral_media_proxy.Pending as error:
            if activity:
                activity('blocked', blockedReason=str(error))
            coral_jobs.update(db, job['job'], state='queued',message=str(error))
            return None
        except Exception as error:
            if activity:
                activity('blocked', blockedReason='Requested analysis failed; previous results preserved.')
            coral_jobs.update(db, job['job'], state='error',
                              message='Analysis failed; previous results preserved. ' + str(error)[:130])
            return None
    finally:
        db.close()

class Analyzer:
    def __init__(self, model, labels, threshold):
        self.labels, self.threshold = read_label_file(labels), max(detection_quality.MIN_CONFIDENCE, float(threshold))
        self.interpreter = make_interpreter(model)
        self.interpreter.allocate_tensors()
        self.inference_lock = threading.Lock()
        self.watchdog = None
    def analyze(self, image_path, orientation=None):
        with Image.open(image_path) as source:
            return self._analyze_image(source, orientation)
    def analyze_bytes(self, image_bytes, orientation=None):
        with Image.open(BytesIO(image_bytes)) as source:
            return self._analyze_image(source, orientation)
    def _analyze_image(self, source, orientation=None):
        image, source_size = source.convert("RGB"), source.size
        if orientation:
            from PIL import ImageOps
            if orientation['mirrorHorizontal']:image=ImageOps.mirror(image)
            if orientation['mirrorVertical']:image=ImageOps.flip(image)
            if orientation['cameraRotation']:image=image.rotate(-orientation['cameraRotation'],expand=True)
            source_size=image.size
        started=time.perf_counter(); detections=[]; rejected=[]
        width,height=source_size
        regions=[(0,0,width,height)]
        if min(width,height)>=300 and hasattr(image,'crop'):
            for x,y in ((0,0),(.4,0),(0,.4),(.4,.4)):
                regions.append((int(x*width),int(y*height),min(width,int((x+.6)*width)),min(height,int((y+.6)*height))))
        for region in regions:
            sample=image if region==regions[0] else image.crop(region)
            with self.inference_lock:
                import contextlib
                guard = getattr(self, 'watchdog', None)
                with guard.inference() if guard else contextlib.nullcontext():
                    _, scale = common.set_resized_input(self.interpreter, sample.size,
                        lambda size: sample.resize(size, Image.Resampling.LANCZOS))
                    self.interpreter.invoke()
                    objects = detect.get_objects(self.interpreter, max(self.threshold,detection_quality.MIN_CONFIDENCE), scale)
            for obj in objects:
                local={'label':self.labels.get(obj.id,f'class {obj.id}'),'confidence':round(obj.score,3),'boxNormalized':[obj.bbox.xmin/sample.size[0],obj.bbox.ymin/sample.size[1],obj.bbox.xmax/sample.size[0],obj.bbox.ymax/sample.size[1]]}
                _,reason=detection_quality.assess(local)
                if reason:
                    rejected.append(dict(local,reason=reason));continue
                box=[(obj.bbox.xmin+region[0])/width,(obj.bbox.ymin+region[1])/height,(obj.bbox.xmax+region[0])/width,(obj.bbox.ymax+region[1])/height]
                item={'label':self.labels.get(obj.id,f'class {obj.id}'),'classId':obj.id,'confidence':round(obj.score,3),'boxNormalized':box}
                value,_=detection_quality.assess(item)
                if value:detections.append(value)
        unique=[]
        for item in sorted(detections,key=lambda d:d['confidence'],reverse=True):
            a=item['boxNormalized']; area=(a[2]-a[0])*(a[3]-a[1])
            def duplicate(other):
                if other['classId']!=item['classId']:return False
                b=other['boxNormalized']; overlap=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
                return overlap/max(1e-9,area+(b[2]-b[0])*(b[3]-b[1])-overlap)>.45
            if not any(duplicate(other) for other in unique):unique.append(item)
        return {"accelerator":"coral", "model":"ssd-mobilenet-v2-coco", "threshold":max(self.threshold,detection_quality.MIN_CONFIDENCE),
            "analysisVersion":ANALYSIS_VERSION,"coordinateSpace":"display" if orientation else "sensor","analyzedOrientation":orientation,
            "inputSha256":hashlib.sha256(image.tobytes()).hexdigest() if hasattr(image,'tobytes') else '',"inferencePasses":len(regions),
            "inferenceMs":round((time.perf_counter()-started)*1000, 1),
            "sourceWidth":source_size[0], "sourceHeight":source_size[1],
            "detections":unique,"rejectedDetections":rejected}

def create_analyzer(model, labels, threshold, remote_config):
    """No explicit opt-in preserves the exact local constructor/import path."""
    if remote_config is None:
        return Analyzer(model, labels, threshold)
    from coral_remote import RemoteAnalyzer, load_config
    config = load_config(remote_config)
    return RemoteAnalyzer(config, threshold) if config else Analyzer(model, labels, threshold)


def watch(analyzer, directory, *, foreground_only=False, archive_only=False):
    if foreground_only and archive_only:
        raise ValueError('Choose either foreground-only or archive-only analysis')
    directory.mkdir(parents=True, exist_ok=True); status = directory / ".coral-status.json"
    watchdog = WorkerWatchdog().start()
    analyzer.watchdog = watchdog
    last_live_mtime, next_scan, pending, known = 0, 0.0, [], {}
    analyzed, next_health_refresh = 0, 0.0
    next_library_scan = time.monotonic() + 5.0
    next_request_scan = 0.0
    library_state = {"available": False, "busy": False, "lastProcessed": None,
                     "error": "", "processed": 0, "policy": {}, "phase": "idle",
                     "lastProgressEpoch": 0, "lastAttemptEpoch": 0, "lastActivityEpoch": 0,
                     "blockedReason": "", "currentName": "", "scannedCandidates": 0,
                     "pendingPreparations": 0}
    try:
        history = sqlite3.connect(Path(CATALOG_DB).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
        try:
            value = history.execute('SELECT MAX(updated_epoch) FROM media_analysis').fetchone()[0]
            if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
                library_state['lastProgressEpoch'] = value
        finally:
            history.close()
    except (OSError, sqlite3.Error, TypeError):
        pass
    library_thread = None
    library_retry_at = {}
    library_scan_state = {}
    policy_lock = threading.RLock()
    status_lock = threading.Lock()
    cpu_meter = CpuMeter()
    cached_settings = load_settings()
    cached_policy = {"allowed": False, "reason": "Starting workflow monitor"}
    cached_motion_epoch = None
    next_policy_refresh = 0.0

    def refresh_policy(force=False):
        nonlocal cached_settings, cached_policy, cached_motion_epoch, next_policy_refresh
        with policy_lock:
            tick = time.monotonic()
            if force or tick >= next_policy_refresh:
                cached_settings = load_settings()
                cached_motion_epoch = latest_motion_epoch(directory)
                cached_policy = evaluate_policy(
                    cached_settings, cpu_percent=cpu_meter.sample(),
                    last_motion_epoch=cached_motion_epoch,
                    worker_available=getattr(analyzer, "backend_available", True))
                next_policy_refresh = tick + 2.0
                library_state["policy"] = dict(cached_policy)
                library_state["backfillOrder"] = cached_settings["backfillOrder"]
            return dict(cached_settings), dict(cached_policy)

    def write_status(*, error="", busy=None, analyzed=0, quarantined=0):
        settings, policy = refresh_policy()
        with status_lock:
            document = {"available": getattr(analyzer, "backend_available", True), "updatedEpoch": time.time(),
                        "busy": bool(pending) if busy is None else bool(busy),
                        "error": str(error)[-240:], "analyzed": analyzed,
                        "quarantined": quarantined, "library": dict(library_state),
                        "worker": {"hostname": getattr(analyzer, "backend_hostname", socket.gethostname()),
                                   "accelerator": "Coral Edge TPU",
                                   "model": "ssd-mobilenet-v2-coco",
                                   "backfillOrder": settings["backfillOrder"]}}
            temporary = status.with_suffix(".tmp")
            temporary.write_text(json.dumps(document, separators=(",", ":")))
            os.replace(temporary, status)

    def backfill_should_pause():
        settings, policy = refresh_policy()
        return not policy["allowed"] or configured_library_root() is None or coral_jobs.pending(CATALOG_DB)

    def library_activity(phase, **details):
        library_state.update(phase=phase, lastActivityEpoch=time.time(), **details)

    while True:
        try:
            watchdog.beat()
            now = time.monotonic()
            if now >= next_health_refresh and hasattr(analyzer, 'check_available'):
                healthy=analyzer.check_available()
                next_health_refresh = now + 10.0
                write_status(error='' if healthy else 'Shared Coral inference broker unavailable',analyzed=analyzed)
            settings, policy = refresh_policy()
            # Explicit requests bypass the optional automatic-backfill schedule.
            # They share the existing archive thread and inference lock: captures
            # and live inference remain on this foreground loop, never a second TPU.
            if (not foreground_only and getattr(analyzer, "backend_available", True)
                    and now >= next_request_scan and (library_thread is None or not library_thread.is_alive())):
                next_request_scan = now + 1.0
                root = configured_library_root()
                if root and coral_jobs.pending(CATALOG_DB):
                    library_state.update(busy=True, phase='preparing', lastAttemptEpoch=time.time(),
                                         blockedReason='', currentName='', mode='manual',
                                         sampleProgress=0, sampleTotal=0)
                    def requested_analysis():
                        try:
                            result = analyze_requested_media(analyzer, root, activity=library_activity)
                            if result:
                                library_state['lastProcessed'] = result
                                library_state['processed'] = int(library_state.get('processed', 0)) + 1
                        except Exception as error:
                            library_state['error'] = str(error)[-180:]
                            library_activity('blocked', blockedReason='Requested analysis could not finish; previous results preserved.')
                        finally:
                            library_state['busy'] = False
                    library_thread = threading.Thread(target=requested_analysis, daemon=True,
                                                      name='coral-on-demand')
                    library_thread.start()
            if not archive_only and now >= next_scan:
                images, invalid, analyzed = [], [], 0
                for image in sorted(directory.glob("event-*.jpg"), reverse=True):
                    try:
                        signature = (image.stat().st_mtime_ns, image.stat().st_size)
                    except FileNotFoundError:
                        continue
                    sidecar = image.with_suffix(".analysis.json")
                    if known.get(image) == signature and sidecar.is_file():
                        analyzed += 1
                        continue
                    (images if valid_jpeg(image) else invalid).append(image)
                invalid, quarantined = quarantine_stale_invalid(invalid, directory)
                pending = []
                for image in images:
                    sidecar = image.with_suffix(".analysis.json")
                    try:
                        current = json.loads(sidecar.read_text())
                        if current.get('analysisVersion',0)<ANALYSIS_VERSION or abs(float(current.get("threshold", -1)) - analyzer.threshold) > .001:
                            pending.append(image)
                        else:
                            known[image] = (image.stat().st_mtime_ns, image.stat().st_size)
                            analyzed += 1
                    except Exception:
                        pending.append(image)
                write_status(error=f"Waiting for {len(invalid)} incomplete image file(s)" if invalid else "",
                             analyzed=analyzed, quarantined=quarantined)
                next_scan = now + 1.0
            if pending:
                image = pending.pop(0); result = analyzer.analyze(image); result["analyzedAt"] = int(time.time())
                destination = image.with_suffix(".analysis.json"); temporary = image.with_suffix(".analysis.tmp")
                temporary.write_text(json.dumps(result,separators=(",",":"))); os.replace(temporary,destination)
                known[image] = (image.stat().st_mtime_ns, image.stat().st_size)
                # New captures remain immediate; historical re-analysis is deliberately paced so
                # a Pi 3 does not sit at its thermal ceiling while clearing a large archive.
                if time.time() - image.stat().st_mtime > 60:
                    time.sleep(.35)
                continue
            else:
                live = directory / ".imx-live.jpg"
                try: live_mtime = live.stat().st_mtime_ns
                except OSError: live_mtime = 0
                if not archive_only and live_mtime > last_live_mtime and valid_jpeg(live):
                    result = analyzer.analyze(live); result["analyzedAt"] = int(time.time())
                    result["frameMtimeNs"] = live_mtime
                    temporary = directory / ".imx-live.analysis.tmp"
                    temporary.write_text(json.dumps(result,separators=(",",":")))
                    os.replace(temporary, directory / ".imx-live.analysis.json")
                    last_live_mtime = live_mtime
                    write_status(analyzed=analyzed)
                    time.sleep(.12)
                    continue
                # Archive enrichment runs outside this foreground loop. The
                # analyzer lock serializes TPU inference, while video decoding
                # and archive I/O cannot stall live/event work.
                if not foreground_only and now >= next_library_scan and (library_thread is None or not library_thread.is_alive()):
                    root = configured_library_root()
                    library_state["available"] = bool(root)
                    if root:
                        settings, policy = refresh_policy(force=True)
                        if not policy["allowed"]:
                            library_state.update(busy=False, error="", policy=dict(policy), phase='blocked',
                                                 blockedReason=policy['reason'], currentName='')
                            next_library_scan = now + 2.0
                            write_status(analyzed=analyzed)
                            continue
                        library_state.update(busy=True, lastAttemptEpoch=time.time(), phase='scanning',
                                             currentName='', blockedReason='', mode='background',
                                             sampleProgress=0, sampleTotal=0)
                        def enrich_library():
                            nonlocal next_library_scan
                            delay = 20.0
                            try:
                                run_settings, _ = refresh_policy(force=True)
                                processed = analyze_next_library_media(
                                    analyzer, root, order=run_settings["backfillOrder"],
                                    video_sample_limit=run_settings["videoSampleLimit"],
                                    should_pause=backfill_should_pause,retry_at=library_retry_at,
                                    scan_state=library_scan_state, activity=library_activity)
                                library_state["error"] = ""
                                if processed:
                                    library_state["lastProcessed"] = processed
                                    library_state["processed"] = int(library_state.get("processed", 0)) + 1
                                    delay = background_delay(processed["kind"], library_scan_state.get("candidateCount", 0))
                            except coral_media_proxy.Pending:
                                library_state["error"] = ""
                                library_activity('blocked', blockedReason='Waiting for shared video preparation.')
                                delay = 3.0
                            except Exception as error:
                                library_state["error"] = str(error)[-180:]
                                library_activity('blocked', blockedReason='Analysis could not finish; previous results preserved.')
                            finally:
                                library_state["busy"] = False
                                next_library_scan = time.monotonic() + delay
                        library_thread = threading.Thread(target=enrich_library, daemon=True,
                                                          name="coral-library-backfill")
                        library_thread.start()
                    else:
                        library_state.update(busy=False, error="",
                            phase='blocked', blockedReason='Waiting for the verified archive library mount',
                            policy={"allowed": False,
                                    "reason": "Waiting for the verified archive library mount"})
                        next_library_scan = now + 20.0
                    write_status(analyzed=analyzed)
                    continue
                time.sleep(.12)
        except Exception as error:
            try:
                library_state.update(busy=False, error=str(error)[-180:])
                write_status(error=str(error)[-240:])
            except Exception:
                pass
            time.sleep(3)

if __name__ == "__main__":
    parser=argparse.ArgumentParser(); parser.add_argument("model"); parser.add_argument("labels")
    parser.add_argument("image",nargs="?"); parser.add_argument("--watch",type=Path)
    parser.add_argument("--remote-config",type=Path)
    roles=parser.add_mutually_exclusive_group()
    roles.add_argument("--foreground-only",action="store_true")
    roles.add_argument("--archive-only",action="store_true")
    parser.add_argument("--threshold",type=float,default=.45); args=parser.parse_args()
    if (args.foreground_only or args.archive_only) and not args.watch:parser.error("analysis role flags require --watch")
    analyzer=create_analyzer(args.model,args.labels,args.threshold,args.remote_config)
    if args.watch: watch(analyzer,args.watch,foreground_only=args.foreground_only,archive_only=args.archive_only)
    elif args.image: print(json.dumps(analyzer.analyze(args.image)))
    else: parser.error("provide IMAGE or --watch DIRECTORY")
