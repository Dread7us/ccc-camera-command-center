"""Safe, persistent policy and live queue reporting for Coral library backfill.

Workflow preferences are stored separately from the catalog and source media.
The worker reads the same file on a short interval so edits take effect without
restarting capture, the web portal, or the TPU service.
"""
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path


CONFIG_PATH = Path(os.environ.get(
    "TCAMERA_CORAL_WORKFLOW_CONFIG", "/var/lib/tcamera-hub/coral-workflow.json"))
CATALOG_PATH = Path(os.environ.get(
    "CAMERA_CATALOG_DB", "/var/lib/camera-storage/catalog.sqlite"))
EVENTS_PATH = Path(os.environ.get(
    "TCAMERA_EVENTS", "/var/lib/tcamera-hub/events"))
STATUS_PATH = EVENTS_PATH / ".coral-status.json"
REQUIRED_ANALYSIS_VERSION = 2

DEFAULT_SETTINGS = {
    "enabled": True,
    "quietMinutes": 0,
    "maxCpuPercent": 100,
    "scheduleEnabled": False,
    "days": [0, 1, 2, 3, 4, 5, 6],
    "startTime": "22:00",
    "endTime": "07:00",
    "backfillOrder": "oldest",
    "videoSampleLimit": 32,
}
_ALLOWED_KEYS = frozenset(DEFAULT_SETTINGS)
_TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def validate_settings(value):
    """Validate the complete, bounded policy object accepted from the UI."""
    if not isinstance(value, dict):
        raise ValueError("Settings must be a JSON object")
    unknown = set(value) - _ALLOWED_KEYS
    if unknown:
        raise ValueError("Unknown workflow setting")
    result = dict(DEFAULT_SETTINGS)
    result.update(value)
    if not isinstance(result["enabled"], bool):
        raise ValueError("Backfill must be enabled or paused")
    if not isinstance(result["scheduleEnabled"], bool):
        raise ValueError("Schedule must be enabled or disabled")
    for key, minimum, maximum in (("quietMinutes", 0, 1440),
                                  ("maxCpuPercent", 5, 100),
                                  ("videoSampleLimit", 1, 64)):
        item = result[key]
        if isinstance(item, bool) or not isinstance(item, int) or not minimum <= item <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}")
    days = result["days"]
    if (not isinstance(days, list) or len(days) > 7
            or any(isinstance(day, bool) or not isinstance(day, int) or day not in range(7)
                   for day in days)):
        raise ValueError("days must contain weekday numbers from 0 to 6")
    result["days"] = sorted(set(days))
    for key in ("startTime", "endTime"):
        if not isinstance(result[key], str) or not _TIME_PATTERN.fullmatch(result[key]):
            raise ValueError(f"{key} must use 24-hour HH:MM time")
    if result["backfillOrder"] not in ("oldest", "newest"):
        raise ValueError("backfillOrder must be oldest or newest")
    return result


def load_settings(path=CONFIG_PATH):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            return dict(DEFAULT_SETTINGS)
        # Ignore future-version fields when reading; writes remain strict.
        return validate_settings({key: item for key, item in value.items()
                                  if key in _ALLOWED_KEYS})
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_SETTINGS)


def save_settings(value, path=CONFIG_PATH):
    settings = validate_settings(value)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".coral-workflow-", suffix=".tmp",
                                             dir=str(target.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(settings, output, separators=(",", ":"))
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        if os.name != "nt":
            directory = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return settings


def schedule_allows(settings, local_time):
    if not settings["scheduleEnabled"]:
        return True
    selected = set(settings["days"])
    if not selected:
        return False
    current = local_time.strftime("%H:%M")
    start, end = settings["startTime"], settings["endTime"]
    if start == end:
        return local_time.weekday() in selected
    if start < end:
        return local_time.weekday() in selected and start <= current < end
    # For an overnight window, the day selection applies to the day it starts.
    if current >= start:
        return local_time.weekday() in selected
    if current < end:
        return (local_time.weekday() - 1) % 7 in selected
    return False


def evaluate_policy(settings, *, now=None, cpu_percent=None, last_motion_epoch=None,
                    worker_available=True):
    """Return whether archive work may start/continue and the user-facing reason."""
    config = validate_settings(settings)
    now = now or datetime.now()
    now_epoch = now.timestamp()
    age = None
    if last_motion_epoch is not None:
        try:
            age = max(0.0, now_epoch - float(last_motion_epoch))
        except (TypeError, ValueError, OverflowError):
            age = None
    allowed, reason = True, "Within the active window · foreground capture has priority"
    if not worker_available:
        allowed, reason = False, "Waiting for the Coral worker/runtime"
    elif not config["enabled"]:
        allowed, reason = False, "Paused by the workflow setting"
    elif not schedule_allows(config, now):
        allowed, reason = False, "Outside the selected days and hours"
    elif config["quietMinutes"] and age is not None and age < config["quietMinutes"] * 60:
        remaining = max(1, int((config["quietMinutes"] * 60 - age + 59) // 60))
        allowed, reason = False, f"Waiting for motion activity to be quiet · about {remaining} min"
    elif cpu_percent is None and config["maxCpuPercent"] < 100:
        allowed, reason = False, "Waiting for a fresh CPU measurement"
    elif cpu_percent is not None and float(cpu_percent) > config["maxCpuPercent"]:
        allowed, reason = False, f"CPU is above the {config['maxCpuPercent']}% background limit"
    return {"allowed": allowed, "reason": reason, "cpuPercent": cpu_percent,
            "lastMotionAgeSeconds": None if age is None else round(age, 1)}


class CpuMeter:
    """Low-cost Linux CPU utilization sampler using deltas from /proc/stat."""

    def __init__(self):
        self._previous = None
        self._sampled_at = 0.0
        self.percent = None

    def sample(self, path="/proc/stat", monotonic=None):
        monotonic = time.monotonic() if monotonic is None else monotonic
        if monotonic - self._sampled_at < 2.0:
            return self.percent
        try:
            fields = Path(path).read_text(encoding="ascii").splitlines()[0].split()
            if fields[0] != "cpu":
                return self.percent
            values = [int(value) for value in fields[1:]]
            if len(values) < 5:
                return self.percent
            total, idle = sum(values), values[3] + values[4]
            current = total, idle
            if self._previous is not None:
                delta_total = total - self._previous[0]
                delta_idle = idle - self._previous[1]
                if delta_total > 0:
                    self.percent = round(max(0.0, min(100.0,
                        100.0 * (delta_total - delta_idle) / delta_total)), 1)
            self._previous = current
            self._sampled_at = monotonic
        except (OSError, ValueError, IndexError):
            return self.percent
        return self.percent


def latest_motion_epoch(events_dir=EVENTS_PATH):
    """Timestamp of the newest completed event JPEG; never scans source media."""
    try:
        newest = 0.0
        for path in Path(events_dir).glob("event-*.jpg"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
        return newest or None
    except OSError:
        return None


_ELIGIBLE_WHERE = "((f.kind='photos' AND (f.name LIKE '%.jpg' OR f.name LIKE '%.jpeg') " \
                  "AND f.name NOT LIKE '%.receiver.jpg' AND f.name NOT LIKE '%.companion.jpg') OR (f.kind='videos' AND " \
                  "(f.name LIKE '%.mp4' OR f.name LIKE '%.mkv' OR f.name LIKE '%.webm' " \
                  "OR f.name LIKE '%.avi')))"


def analysis_queue_sql():
    """Shared worker/report eligibility; the fixed query aliases are f and a."""
    source = "(a.camera IS NOT NULL AND a.source_sha=f.sha AND a.source_bytes=f.bytes AND a.source_mtime=f.mtime)"
    version = ("CASE WHEN json_valid(a.payload) THEN CASE WHEN "
               "json_type(a.payload,'$.analysisVersion')='integer' THEN "
               "json_extract(a.payload,'$.analysisVersion') ELSE 0 END ELSE 0 END")
    new = "NOT COALESCE(" + source + ",0)"
    upgrade = "(" + source + " AND (" + version + ")<" + str(REQUIRED_ANALYSIS_VERSION) + ")"
    current = "(" + source + " AND (" + version + ")>=" + str(REQUIRED_ANALYSIS_VERSION) + ")"
    return dict(source=source, version=version, new=new, upgrade=upgrade,
                current=current, pending="(" + new + " OR " + upgrade + ")",
                priority="CASE WHEN " + new + " THEN 0 ELSE 1 END")


def queue_metrics(db_path=CATALOG_PATH, *, order="oldest", limit=12):
    """Count current results and separate new work from legacy-result refreshes."""
    if order not in ("oldest", "newest"):
        order = "oldest"
    if not Path(db_path).is_file():
        return {"available": False, "total": 0, "analyzed": 0, "pending": 0,
                "percent": 0.0, "byKind": {}, "items": [],
                "pendingNew": 0, "pendingUpgrade": 0, "annotated": 0,
                "requiredAnalysisVersion": REQUIRED_ANALYSIS_VERSION,
                "error": "Library catalog is unavailable"}
    try:
        db = sqlite3.connect(str(db_path), timeout=3)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        clauses = analysis_queue_sql()
        aggregates = ",".join("COALESCE(SUM(CASE WHEN " + clauses[key] + " THEN 1 ELSE 0 END),0)"
                              for key in ("current", "new", "upgrade", "source"))
        total, analyzed, pending_new, pending_upgrade, annotated = db.execute(
            "SELECT COUNT(*)," + aggregates + " "
            "FROM files f LEFT JOIN media_analysis a ON a.camera=f.camera AND a.id=f.id "
            "WHERE " + _ELIGIBLE_WHERE).fetchone()
        direction = "ASC" if order == "oldest" else "DESC"
        pending = db.execute(
            "SELECT f.camera,f.id,f.name,f.kind,f.bytes,f.epoch,CASE WHEN " + clauses['new'] +
            " THEN 'new' ELSE 'upgrade' END pendingReason," + clauses['version'] + " analysisVersion FROM files f "
            "LEFT JOIN media_analysis a ON a.camera=f.camera AND a.id=f.id WHERE " +
            _ELIGIBLE_WHERE + " AND " + clauses['pending'] +
            " ORDER BY " + clauses['priority'] + f",f.epoch {direction} LIMIT ?", (max(1, min(24, int(limit))),)
        ).fetchall()
        kinds = db.execute(
            "SELECT f.kind,COUNT(*)," + aggregates + " "
            "FROM files f LEFT JOIN media_analysis a ON a.camera=f.camera AND a.id=f.id "
            "WHERE " + _ELIGIBLE_WHERE + " GROUP BY f.kind").fetchall()
        total, analyzed = int(total), int(analyzed)
        by_kind = {str(row[0]): {"total": int(row[1]), "analyzed": int(row[2]),
                                 "pending": int(row[3]) + int(row[4]),
                                 "pendingNew": int(row[3]), "pendingUpgrade": int(row[4]),
                                 "annotated": int(row[5])}
                   for row in kinds}
        return {"available": True, "total": total, "analyzed": analyzed,
                "pending": int(pending_new) + int(pending_upgrade),
                "pendingNew": int(pending_new), "pendingUpgrade": int(pending_upgrade),
                "annotated": int(annotated), "requiredAnalysisVersion": REQUIRED_ANALYSIS_VERSION,
                "percent": round((100 * analyzed / total), 1) if total else 100.0,
                "byKind": by_kind, "items": [dict(row) for row in pending]}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {"available": False, "total": 0, "analyzed": 0, "pending": 0,
                "percent": 0.0, "byKind": {}, "items": [],
                "pendingNew": 0, "pendingUpgrade": 0, "annotated": 0,
                "requiredAnalysisVersion": REQUIRED_ANALYSIS_VERSION,
                "error": "Library catalog is unavailable"}
    finally:
        try:
            db.close()
        except UnboundLocalError:
            pass


def execution_status(library, *, fresh, heartbeat_stalled, policy, pending, epoch):
    """Separate a responsive loop from useful analysis progress, using local state."""
    phase = library.get('phase')
    if phase not in ('scanning', 'preparing', 'analyzing', 'analysis-original', 'idle', 'blocked'):
        phase = 'unknown'

    def age(key):
        try:
            value = float(library.get(key, 0))
            if not 0 < value <= epoch + 5 or not math.isfinite(value):
                return None
            return round(max(0, epoch - value), 1)
        except (TypeError, ValueError, OverflowError):
            return None

    progress_age, activity_age = age('lastProgressEpoch'), age('lastActivityEpoch')
    reason = str(library.get('blockedReason') or '')[:240]
    active = library.get('busy') is True
    progress_stalled = (fresh and active and phase in ('analyzing', 'analysis-original', 'scanning')
                        and activity_age is not None and activity_age > 120)
    if not fresh:
        state = 'stalled' if heartbeat_stalled else 'unavailable'
        message = 'Worker stopped reporting; analysis progress is unknown' if heartbeat_stalled else 'Waiting for the Coral worker'
    elif progress_stalled:
        state, message = 'stalled', 'Worker is responding, but analysis progress has stopped'
    elif phase == 'blocked':
        state, message = 'blocked', reason or 'Analysis is waiting for required media preparation'
    elif active and phase in ('analyzing', 'analysis-original'):
        state, message = 'analyzing', 'Analyzing requested media' if library.get('mode') == 'manual' else 'Analyzing library media'
    elif phase == 'preparing':
        state, message = 'preparing', reason or 'Waiting for video preparation; Coral has not started this file'
    elif not policy.get('allowed', False):
        state, message = 'paused', str(policy.get('reason') or 'Waiting for the workflow policy')[:240]
    elif active and phase == 'scanning':
        state, message = 'scanning', 'Checking the next eligible files'
    elif pending:
        state, message = 'waiting', 'Files are queued; waiting for the next analysis pass'
    else:
        state, message = 'idle', 'No eligible files are waiting'
    samples = library.get('sampleProgress', 0)
    total = library.get('sampleTotal', 0)
    if type(samples) is not int or type(total) is not int or not 0 <= samples <= total <= 64:
        samples, total = 0, 0
    return dict(executionState=state, phase=phase, message=message,
                busy=state == 'analyzing', progressStalled=progress_stalled,
                lastProgressAgeSeconds=progress_age, lastActivityAgeSeconds=activity_age,
                lastAttemptAgeSeconds=age('lastAttemptEpoch'),
                currentName=str(library.get('currentName') or '')[:240],
                sampleProgress=samples, sampleTotal=total,
                blockedReason=reason,
                progressDelayed=bool(pending and progress_age is not None and progress_age > 300))


def status_payload(*, config_path=CONFIG_PATH, catalog_path=CATALOG_PATH,
                   status_path=STATUS_PATH, now=None):
    settings = load_settings(config_path)
    worker = {}
    try:
        worker = json.loads(Path(status_path).read_text(encoding="utf-8"))
        if not isinstance(worker, dict):
            worker = {}
    except (OSError, ValueError, TypeError):
        worker = {}
    library = worker.get("library") if isinstance(worker.get("library"), dict) else {}
    runtime = worker.get("worker") if isinstance(worker.get("worker"), dict) else {}
    policy = library.get("policy") if isinstance(library.get("policy"), dict) else {}
    epoch = (now.timestamp() if now is not None else time.time())
    try:
        updated = float(worker.get("updatedEpoch", 0))
        status_age = max(0.0, epoch - updated) if math.isfinite(updated) and 0 < updated <= epoch + 5 else float('inf')
    except (TypeError, ValueError, OverflowError):
        status_age = float("inf")
    worker_fresh = bool(worker.get("available")) and status_age <= 20.0
    worker_stalled = bool(worker) and status_age > 20.0
    worker_error = str(library.get("error") or worker.get("error") or "")[:200]
    if worker_stalled and not worker_error:
        worker_error = "Coral worker heartbeat is stale; background analysis may be stuck"
    if not worker_fresh:
        policy = dict(policy, allowed=False, reason=worker_error or 'Waiting for a fresh Coral worker heartbeat')
    queue = queue_metrics(catalog_path, order=settings["backfillOrder"])
    execution = execution_status(library, fresh=worker_fresh, heartbeat_stalled=worker_stalled,
                                 policy=policy, pending=queue['pending'], epoch=epoch)
    if execution['progressStalled'] and not worker_error:
        worker_error = execution['message']
    return {"settings": settings,
            "queue": queue,
            "worker": {"available": worker_fresh,
                       **execution,
                       "reportedBusy": bool(library.get("busy")),
                       "stalled": worker_stalled or execution['progressStalled'],
                       "statusAgeSeconds": None if status_age == float("inf") else round(status_age, 1),
                       "error": worker_error,
                       "lastProcessed": library.get("lastProcessed"),
                       "model": str(runtime.get("model") or ""),
                       "hostname": str(runtime.get("hostname") or ""),
                       "accelerator": str(runtime.get("accelerator") or "")},
            "policy": policy, "serverTime": (now or datetime.now()).isoformat(timespec="seconds")}
