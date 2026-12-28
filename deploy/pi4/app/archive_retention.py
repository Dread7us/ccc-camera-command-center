"""Validated archive-retention policy and read-only expiry previews.

Deletion is deliberately performed by storage_bridge, which verifies the
configured external archive mount and removes each indexed source and its
metadata together.  This module owns only the policy and preview calculations.
"""
import json
import os
import re
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path


DEFAULT_SETTINGS = {
    "enabled": False,
    "retentionDays": 365,
    "runTime": "03:30",
}
_TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def validate_settings(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULT_SETTINGS):
        raise ValueError("Retention settings must be a supported JSON object")
    result = dict(DEFAULT_SETTINGS)
    result.update(value)
    if not isinstance(result["enabled"], bool):
        raise ValueError("Automatic retention must be enabled or disabled")
    days = result["retentionDays"]
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
        raise ValueError("Retention age must be between 1 and 3650 days")
    if not isinstance(result["runTime"], str) or not _TIME_PATTERN.fullmatch(result["runTime"]):
        raise ValueError("Retention time must use 24-hour HH:MM time")
    return result


def load_settings(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            return dict(DEFAULT_SETTINGS)
        return validate_settings({key: item for key, item in value.items()
                                  if key in DEFAULT_SETTINGS})
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_SETTINGS)


def save_settings(value, path):
    settings = validate_settings(value)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".archive-retention-", suffix=".tmp",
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


def run_is_due(settings, now=None, last_run_date=""):
    """Daily local-time schedule; catch up once after downtime, never twice/day."""
    config = validate_settings(settings)
    if not config["enabled"]:
        return False
    now = now or datetime.now()
    today = now.date().isoformat()
    return today != str(last_run_date or "") and now.strftime("%H:%M") >= config["runTime"]


def preview(db_path, retention_days, *, now_epoch=None):
    """Estimate indexed archive records/bytes older than the requested age."""
    try:
        days = int(retention_days)
        if isinstance(retention_days, bool) or not 1 <= days <= 3650:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return {"available": False, "items": 0, "bytes": 0,
                "error": "Retention age is invalid"}
    path = Path(db_path)
    if not path.is_file():
        return {"available": False, "items": 0, "bytes": 0,
                "error": "Library catalog is unavailable"}
    cutoff = (time.time() if now_epoch is None else float(now_epoch)) - days * 86400
    db = None
    try:
        db = sqlite3.connect(str(path), timeout=3)
        db.execute("PRAGMA query_only=ON")
        row = db.execute("SELECT COUNT(*),COALESCE(SUM(bytes),0) FROM files "
                         "WHERE epoch>0 AND epoch<?", (cutoff,)).fetchone()
        return {"available": True, "retentionDays": days,
                "cutoffEpoch": cutoff, "items": int(row[0]), "bytes": int(row[1]),
                "error": ""}
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return {"available": False, "items": 0, "bytes": 0,
                "error": "Could not read the library catalog"}
    finally:
        if db is not None:
            db.close()
