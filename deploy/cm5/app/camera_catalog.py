#!/usr/bin/env python3
"""Safe discovery and selection of Raspberry Pi and V4L2 camera inputs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import camera_runtime


DATA = Path(os.environ.get("TCAMERA_DATA", "/var/lib/tcamera-hub"))
SELECTION = DATA / "camera-selection.json"
LOCK = threading.RLock()
CACHE = []
CACHE_TIME = 0.0
INTERNAL_VIDEO_NAMES = (
    "bcm2835-codec", "bcm2835-isp", "bcm2835-unicam", "rpivid", "pispbe",
    "unicam", "isp output", "isp input", "image_fx", "codec",
)

KNOWN_CSI_OVERLAYS = {
    "ov5647": "OV5647 / Camera Module 1",
    "imx219": "IMX219 / Camera Module 2",
    "imx708": "IMX708 / Camera Module 3 or Arducam 12 MP",
    "imx415": "Arducam IMX415 / 8.3 MP STARVIS",
    "imx477": "IMX477 / HQ Camera",
    "imx296": "IMX296 / Global Shutter Camera",
    "imx290": "IMX290 / IMX327",
    "imx378": "IMX378",
    "ov9281": "OV9281",
}


def boot_camera_config():
    """Describe the firmware camera configuration without changing it.

    A CSI sensor whose overlay is wrong is invisible to libcamera, so this
    diagnostic must not pretend that an empty camera catalog is merely a USB
    hot-plug state.  The active boot intent is returned to the UI and health
    API so an overlay mismatch remains actionable after every reboot.
    """
    paths = (Path("/boot/firmware/config.txt"), Path("/boot/config.txt"))
    path = next((candidate for candidate in paths if candidate.is_file()), None)
    result = {"path": str(path) if path else "", "autoDetect": None,
              "cameraOverlays": [], "activeCameraOverlay": "",
              "activeCameraLabel": "", "activeCameraLabels": [],
              "supportedOverlays": KNOWN_CSI_OVERLAYS}
    if path is None:
        result["error"] = "Raspberry Pi boot config was not found"
        return result
    try:
        for raw in path.read_text(errors="replace").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("camera_auto_detect="):
                result["autoDetect"] = line.split("=", 1)[1].strip() == "1"
                continue
            if not line.startswith("dtoverlay="):
                continue
            value = line.split("=", 1)[1].strip()
            name = value.split(",", 1)[0].strip().lower()
            # Keep this as a diagnostic hint, not a whitelist for discovery:
            # future sensor overlays should still be reported even before this
            # app knows their marketing names.
            if name in KNOWN_CSI_OVERLAYS or re.fullmatch(r"(?:imx|ov|vd)\d+[a-z0-9_-]*", name):
                result["cameraOverlays"].append(value)
                result["activeCameraOverlay"] = value
                label = KNOWN_CSI_OVERLAYS.get(name, f"{name.upper()} / CSI camera")
                result["activeCameraLabel"] = label
                if label not in result["activeCameraLabels"]:
                    result["activeCameraLabels"].append(label)
    except OSError as error:
        result["error"] = str(error)[-160:]
    return result


def _run(arguments, timeout=8, env=None):
    try:
        process = subprocess.Popen(
            arguments,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=1)
            except Exception:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except Exception:
                    pass
                stdout, stderr = "", ""
        return (stdout or "") + (stderr or "")
    except (OSError, subprocess.SubprocessError):
        return ""


def _rpicam_env():
    return camera_runtime.rpicam_env()


def _identity(prefix, *parts):
    material = "\0".join(str(part) for part in parts if part).encode("utf-8", "replace")
    return f"{prefix}-{hashlib.sha256(material).hexdigest()[:16]}"


def _best_mode(modes):
    if not modes:
        return {"width": 1280, "height": 720, "fps": 10.0, "pixelFormat": ""}
    practical = [mode for mode in modes
                 if mode["width"] <= 1920 and mode["height"] <= 1440]
    candidates = practical or sorted(modes, key=lambda mode: mode["width"] * mode["height"])[:1]
    preference = {"MJPG": 4, "JPEG": 4, "H264": 3, "NV12": 2,
                  "YUYV": 1, "YUY2": 1}
    return max(candidates, key=lambda mode: (
        preference.get(mode.get("pixelFormat", ""), 0),
        mode["width"] * mode["height"], min(float(mode.get("fps", 0)), 30)))


def _libcamera_catalog():
    executable = next((path for name in ("rpicam-hello", "rpicam-still", "libcamera-hello")
                       if (path := camera_runtime.rpicam_binary(name))), None)
    if not executable:
        return []
    output = _run([executable, "--list-cameras"], timeout=4, env=_rpicam_env())
    header = re.compile(r"^\s*(\d+)\s*:\s*([^\s]+)\s*\[(\d+)x(\d+)[^\]]*\]\s*\((.+)\)\s*$")
    records = []
    current = None
    for line in output.splitlines():
        match = header.match(line)
        if match:
            index, model, width, height, location = match.groups()
            current = {
                "id": _identity("libcamera", model, location),
                "backend": "libcamera", "kind": "ribbon/libcamera",
                "index": int(index), "device": location, "model": model,
                "label": f"{model.upper()} · Camera ribbon/libcamera",
                "driver": "libcamera", "bus": location,
                "modes": [{"width": int(width), "height": int(height),
                           "fps": 0.0, "pixelFormat": "sensor"}],
                "formats": ["sensor"], "connected": True,
            }
            records.append(current)
            continue
        if current is not None:
            for width, height, fps in re.findall(
                    r"(\d+)x(\d+)\s*\[([0-9.]+)\s*fps", line, re.IGNORECASE):
                current["modes"].append({"width": int(width), "height": int(height),
                                         "fps": float(fps), "pixelFormat": "sensor"})
    for record in records:
        record["capture"] = _best_mode(record["modes"])
    return records


def _active_libcamera():
    """Reuse the worker heartbeat instead of probing an already-open CSI camera."""
    try:
        status = json.loads((DATA / "events" / ".companion-status.json").read_text())
        heartbeat = int(status.get("heartbeatEpoch", 0) or 0)
        camera = status.get("camera")
        # A fresh worker heartbeat owns this CSI camera even while the sensor
        # is warming or being restarted. Probing the same pipeline during that
        # transition can create an endless discover/restart loop.
        if (time.time() - heartbeat < 20 and isinstance(camera, dict) and
                camera.get("backend") == "libcamera" and camera.get("id")):
            return camera
    except (OSError, ValueError, TypeError):
        pass
    return None


def _properties(device):
    output = _run(["/usr/bin/udevadm", "info", "--query=property", f"--name={device}"], 4)
    values = {}
    for line in output.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values


def _v4l_modes(device):
    tool = shutil.which("v4l2-ctl")
    if not tool:
        return [], ""
    details = _run([tool, "--device", device, "--all"], timeout=6)
    if not re.search(r"\bVideo Capture(?: Multiplanar)?\b", details):
        return [], details
    listing = _run([tool, "--device", device, "--list-formats-ext"], timeout=8)
    modes = []
    pixel_format = ""
    current_size = None
    for line in listing.splitlines():
        format_match = re.search(r"\[[0-9]+\]:\s+'([^']+)'", line)
        if format_match:
            pixel_format = format_match.group(1).upper()
            current_size = None
            continue
        size_match = re.search(r"Size:\s+Discrete\s+(\d+)x(\d+)", line)
        if size_match:
            current_size = (int(size_match.group(1)), int(size_match.group(2)))
            modes.append({"width": current_size[0], "height": current_size[1],
                          "fps": 0.0, "pixelFormat": pixel_format})
            continue
        fps_match = re.search(r"\(([0-9.]+)\s+fps\)", line, re.IGNORECASE)
        if fps_match and current_size and modes:
            modes[-1]["fps"] = max(modes[-1]["fps"], float(fps_match.group(1)))
    return modes[:96], details


def _v4l2_catalog(libcamera_records):
    records = []
    by_id = {}
    stable_root = Path("/dev/v4l/by-id")
    if stable_root.is_dir():
        for link in stable_root.iterdir():
            try:
                by_id[str(link.resolve())] = str(link)
            except OSError:
                pass
    for path in sorted(Path("/dev").glob("video[0-9]*"),
                       key=lambda item: int(item.name[5:])):
        device = str(path)
        try:
            name = Path(f"/sys/class/video4linux/{path.name}/name").read_text().strip()
        except OSError:
            name = path.name
        if any(token in name.lower() for token in INTERNAL_VIDEO_NAMES):
            continue
        modes, details = _v4l_modes(device)
        if not modes:
            continue
        properties = _properties(device)
        card_match = re.search(r"Card type\s*:\s*(.+)", details)
        bus_match = re.search(r"Bus info\s*:\s*(.+)", details)
        driver_match = re.search(r"Driver name\s*:\s*(.+)", details)
        card = (properties.get("ID_V4L_PRODUCT") or
                (card_match.group(1).strip() if card_match else name))
        bus = (properties.get("ID_PATH") or properties.get("ID_SERIAL") or
               (bus_match.group(1).strip() if bus_match else device))
        stable_device = by_id.get(str(path.resolve()), device)
        # A libcamera camera may also expose raw/internal V4L nodes. Avoid a
        # duplicate entry if its device-tree location is already catalogued.
        if any(record.get("bus") == bus for record in libcamera_records):
            continue
        record = {
            "id": _identity("v4l2", bus, card), "backend": "v4l2",
            "kind": "USB/capture", "index": None, "device": stable_device,
            "model": card, "label": f"{card} · USB/video capture",
            "driver": driver_match.group(1).strip() if driver_match else "v4l2",
            "bus": bus, "modes": modes,
            "formats": sorted({mode["pixelFormat"] for mode in modes}),
            "connected": True,
        }
        record["capture"] = _best_mode(modes)
        records.append(record)
    return records


def _pixy_catalog():
    """Expose an attached Pixy2 as a preview source, never a capture input."""
    root = Path("/sys/bus/usb/devices")
    records = []
    try:
        devices = list(root.iterdir())
    except OSError:
        return records
    for device in devices:
        try:
            vendor = (device / "idVendor").read_text().strip().lower()
            product = (device / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if (vendor, product) != ("b1ac", "f000"):
            continue
        try:
            serial = (device / "serial").read_text().strip()
        except OSError:
            serial = ""
        bus = "usb:" + (serial or device.name)
        mode = {"width": 316, "height": 208, "fps": 0.0,
                "pixelFormat": "BAYER_BGGR8"}
        records.append({
            "id": _identity("pixy2", bus, vendor, product),
            "backend": "pixy", "kind": "USB/preview-only", "index": None,
            "device": bus, "model": "Pixy2", "label": "Pixy2 · USB camera",
            "driver": "libpixyusb2", "bus": bus, "modes": [mode],
            "formats": ["BAYER_BGGR8"], "capture": mode,
            "connected": True, "previewOnly": True,
        })
    return records


def discover(force=False):
    """Return serializable capture inputs, never codec/ISP/output-only nodes."""
    global CACHE, CACHE_TIME
    with LOCK:
        if not force and CACHE_TIME and time.monotonic() - CACHE_TIME < 60:
            return [dict(camera) for camera in CACHE]
        active = _active_libcamera()
        libcamera = _libcamera_catalog()
        if active and active.get("id") and not any(
                camera.get("id") == active.get("id") for camera in libcamera):
            libcamera.append(active)
        CACHE = libcamera + _v4l2_catalog(libcamera) + _pixy_catalog()
        CACHE_TIME = time.monotonic()
        return [dict(camera) for camera in CACHE]


def configured_id():
    try:
        value = json.loads(SELECTION.read_text()).get("id", "auto")
        return value if isinstance(value, str) and value else "auto"
    except (OSError, ValueError, TypeError):
        return "auto"


def _rank(camera):
    mode = camera.get("capture", {})
    pixels = int(mode.get("width", 0)) * int(mode.get("height", 0))
    # Preserve the proven ribbon-camera path by default; external sources can
    # be selected explicitly from Settings without unstable /dev/video numbers.
    return (2 if camera.get("backend") == "libcamera" else 1, pixels,
            float(mode.get("fps", 0)))


def _missing_configured_sensors(boot, cameras):
    """Identify configured CSI overlays absent from the live sensor inventory."""
    detected = [re.sub(r"[^a-z0-9]", "", str(camera.get("model", "")).lower())
                for camera in cameras if camera.get("backend") == "libcamera"]
    missing = []
    for profile in boot.get("cameraOverlays", []):
        name = str(profile).split(",", 1)[0].strip().lower()
        key = re.sub(r"[^a-z0-9]", "", name)
        if not key or any(key in model for model in detected):
            continue
        missing.append(KNOWN_CSI_OVERLAYS.get(name, f"{name.upper()} / CSI camera"))
    return list(dict.fromkeys(missing))


def selection(force=False):
    cameras = discover(force=force)
    requested = configured_id()
    selectable = [camera for camera in cameras if not camera.get("previewOnly")]
    selected = next((camera for camera in selectable if camera["id"] == requested), None)
    fallback = False
    if selected is None and selectable:
        selected = max(selectable, key=_rank)
        fallback = requested != "auto"
    boot = boot_camera_config()
    hint = ""
    missing_profiles = _missing_configured_sensors(boot, cameras)
    if missing_profiles:
        hint = ("Configured CSI profile(s) not present in the live camera scan: "
                + ", ".join(missing_profiles) + ". Other detected cameras are retained. "
                "Check that sensor's overlay, connector assignment, and ribbon seating.")
        if any("imx415" in profile.lower() for profile in boot.get("cameraOverlays", [])):
            hint += (" Arducam specifies Raspberry Pi OS released on/after 2025-05-06, "
                     "kernel 6.12.25+, and libcamera 0.5.0+rpi20250707-4+; verify "
                     "the libcamera runtime CCC launches, not only the system package.")
    has_csi = any(camera.get("backend") == "libcamera" for camera in selectable)
    if not has_csi and not hint:
        profiles = boot.get("cameraOverlays", [])
        if profiles:
            hint = ("No CSI ribbon camera is currently enumerated. The configured "
                    "sensor/connector profiles were " + ", ".join(profiles) +
                    ". USB cameras remain available; check that the ribbon and "
                    "carrier-board CSI route match the actual sensor. Power off "
                    "before reseating any camera cable.")
        elif not cameras:
            hint = ("No compatible ribbon or USB camera is currently visible; "
                    "check the camera connection and supported sensor driver.")
    if not cameras and not hint:
        if boot.get("activeCameraOverlay"):
            hint = ("No CSI camera answered the configured boot driver "
                    f"{', '.join(boot.get('cameraOverlays', [boot['activeCameraOverlay']]))}; verify the sensor model, "
                    "ribbon orientation, connector latch, and reboot state")
        elif boot.get("autoDetect") is False:
            hint = ("Camera auto-detection is disabled but no supported CSI "
                    "camera overlay is configured")
        else:
            hint = "No compatible ribbon or USB camera is currently visible"
    return {"deviceId": device_identity(), "hostname": socket.gethostname(),
            "configured": requested, "selected": selected, "fallback": fallback,
            "cameras": cameras, "bootConfig": boot, "detectionHint": hint}


def device_identity():
    """Stable opaque identity shared across this device's network interfaces."""
    parts = []
    try:
        serial = Path("/proc/device-tree/serial-number").read_bytes().rstrip(b"\0").decode("ascii", "ignore").strip()
        if serial and set(serial) != {"0"}:
            parts.append("serial:" + serial.lower())
    except OSError:
        pass
    try:
        machine_id = Path("/etc/machine-id").read_text().strip()
        if machine_id:
            parts.append("machine:" + machine_id.lower())
    except OSError:
        pass
    if not parts:
        parts.append("hostname:" + socket.gethostname().lower())
    return hashlib.sha256(("tcamera-device-v1|" + "|".join(parts)).encode()).hexdigest()[:24]


def choose():
    return selection()["selected"]


def save_selection(camera_id):
    if camera_id != "auto" and not any(camera["id"] == camera_id and not camera.get("previewOnly")
                                        for camera in discover(force=True)):
        raise ValueError("That camera is no longer connected")
    DATA.mkdir(parents=True, exist_ok=True)
    temporary = SELECTION.with_suffix(".tmp")
    temporary.write_text(json.dumps({"id": camera_id}, separators=(",", ":")))
    os.replace(temporary, SELECTION)
    return selection()
