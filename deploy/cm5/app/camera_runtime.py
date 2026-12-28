"""Resolve Raspberry Pi camera applications across stock and custom installs."""

from __future__ import annotations

import os
import posixpath
import shutil


CUSTOM_BIN_DIRS = ("/usr/local/tcamera-rpicam/bin",)
SYSTEM_BIN_DIRS = ("/usr/bin",)
CUSTOM_LIBRARY_DIRS = (
    "/usr/local/tcamera-rpicam/lib/aarch64-linux-gnu",
    "/usr/local/tcamera-libcamera/lib/aarch64-linux-gnu",
)


def rpicam_binary(name: str) -> str | None:
    """Return a configured, installed custom, or stock distro binary.

    Explicit per-binary overrides remain authoritative. Otherwise, custom CCC
    builds win when present, and stock Raspberry Pi OS binaries are the safe
    fallback after a clean OS install.
    """
    override_name = {
        "rpicam-hello": "TCAMERA_RPICAM_HELLO",
        "rpicam-still": "TCAMERA_RPICAM_STILL",
        "rpicam-vid": "TCAMERA_RPICAM_VID",
        "libcamera-hello": "TCAMERA_LIBCAMERA_HELLO",
    }.get(name, "TCAMERA_" + name.upper().replace("-", "_"))
    override = os.environ.get(override_name)
    if override:
        return override

    directories = []
    configured_dir = os.environ.get("TCAMERA_RPICAM_BIN")
    if configured_dir:
        directories.append(configured_dir)
    directories.extend(CUSTOM_BIN_DIRS)
    directories.extend(SYSTEM_BIN_DIRS)
    for directory in dict.fromkeys(directories):
        # The target runtime is Linux, while these unit tests also run on
        # Windows; keep Linux search paths stable on both hosts.
        candidate = posixpath.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which(name)


def rpicam_env() -> dict[str, str]:
    """Prepare a camera-app environment without poisoning stock library lookup."""
    env = os.environ.copy()
    explicit = env.get("TCAMERA_RPICAM_LIBRARY_PATH")
    if explicit:
        custom_paths = [explicit]
    else:
        custom_paths = [path for path in CUSTOM_LIBRARY_DIRS if os.path.isdir(path)]
    existing = env.get("LD_LIBRARY_PATH", "")
    paths = custom_paths + ([existing] if existing else [])
    if paths:
        env["LD_LIBRARY_PATH"] = ":".join(paths)
    else:
        env.pop("LD_LIBRARY_PATH", None)
    env.setdefault("LIBCAMERA_LOG_LEVELS", "*:WARN")
    return env
