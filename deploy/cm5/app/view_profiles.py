#!/usr/bin/env python3
"""Persistent, per-physical-camera display orientation settings."""

from __future__ import annotations

import json
import os
import threading
import urllib.parse
from pathlib import Path


DATA = Path(os.environ.get("TCAMERA_DATA", "/var/lib/tcamera-hub"))
SETTINGS = DATA / "view-settings.json"
LOCK = threading.RLock()
DEFAULTS = {
    "cameraRotation": 0,
    "mirrorHorizontal": False,
    "mirrorVertical": False,
    "fitMode": "contain",
}
CAPABILITIES = {
    "rotation": True,
    "arbitraryRotation": True,
    "mirrorHorizontal": True,
    "mirrorVertical": True,
    "fitModes": ["contain", "cover"],
}


def _read_document():
    try:
        value = json.loads(SETTINGS.read_text())
        if isinstance(value, dict) and isinstance(value.get("cameras"), dict):
            return value
    except (OSError, ValueError, TypeError):
        pass
    return {"version": 2, "cameras": {}}


def _camera_id(catalog, requested=""):
    if requested:
        return requested
    try:
        selected = catalog.selection().get("selected")
        if isinstance(selected, dict) and selected.get("id"):
            return str(selected["id"])
    except Exception:
        pass
    return "default"


def _profile(document, camera_id):
    saved = document.get("cameras", {}).get(camera_id, {})
    profile = dict(DEFAULTS)
    if isinstance(saved, dict):
        profile.update({key: saved[key] for key in DEFAULTS if key in saved})
    profile["cameraId"] = camera_id
    profile["capabilities"] = CAPABILITIES
    return profile


def _validate(patch):
    clean = {}
    if "cameraRotation" in patch:
        value = patch["cameraRotation"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not -359 <= value <= 359:
            raise ValueError("Rotation must be between -359 and 359 degrees")
        clean["cameraRotation"] = int(value)
    for key in ("mirrorHorizontal", "mirrorVertical"):
        if key in patch:
            if type(patch[key]) is not bool:
                raise ValueError("Mirror settings must be on or off")
            clean[key] = patch[key]
    if "fitMode" in patch:
        if patch["fitMode"] not in ("contain", "cover"):
            raise ValueError("Frame fit must be contain or cover")
        clean["fitMode"] = patch["fitMode"]
    return clean


def _save(camera_id, patch):
    clean = _validate(patch)
    with LOCK:
        document = _read_document()
        existing = document["cameras"].get(camera_id, {})
        profile = dict(DEFAULTS)
        if isinstance(existing, dict):
            profile.update({key: existing[key] for key in DEFAULTS if key in existing})
        profile.update(clean)
        document["version"] = 2
        document["cameras"][camera_id] = profile
        DATA.mkdir(parents=True, exist_ok=True)
        temporary = SETTINGS.with_suffix(".tmp")
        temporary.write_text(json.dumps(document, separators=(",", ":")) + "\n")
        os.chmod(temporary, 0o640)
        os.replace(temporary, SETTINGS)
        return _profile(document, camera_id)


def _send(handler, status, payload, cors=False):
    body = json.dumps(payload, separators=(",", ":")).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    if cors:
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("Vary", "Origin")
    handler.end_headers()
    handler.wfile.write(body)


def handle(handler, catalog, post=False):
    """Handle orientation endpoints; return False for unrelated requests."""
    parsed = urllib.parse.urlsplit(handler.path)
    if parsed.path not in ("/view/settings", "/monitor/profile"):
        return False
    if post and parsed.path != "/view/settings":
        return False
    try:
        requested = urllib.parse.parse_qs(parsed.query).get("camera", [""])[0]
        if post:
            length = int(handler.headers.get("Content-Length", "0") or 0)
            if length < 0 or length > 65536:
                raise ValueError("Invalid settings request size")
            payload = json.loads(handler.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("Settings must be a JSON object")
            camera_id = _camera_id(catalog, str(payload.get("cameraId") or requested))
            profile = _save(camera_id, payload)
        else:
            camera_id = _camera_id(catalog, requested)
            with LOCK:
                profile = _profile(_read_document(), camera_id)
        if parsed.path == "/monitor/profile":
            profile["previewPath"] = "/monitor/preview.jpg"
        _send(handler, 200, profile, cors=parsed.path == "/monitor/profile")
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        _send(handler, 400, {"error": str(error)})
    except Exception as error:
        _send(handler, 503, {"error": "Orientation settings unavailable", "detail": str(error)[-200:]})
    return True
