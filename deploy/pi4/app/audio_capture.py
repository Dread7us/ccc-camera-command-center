#!/usr/bin/env python3
"""Hot-plug USB microphone discovery and one-to-many live MP3 broadcast."""

from __future__ import annotations

import hashlib
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path


ASOUND = Path("/proc/asound")
SND = Path("/dev/snd")


def _clean(text, fallback="USB microphone"):
    value = " ".join(str(text or "").replace("\x00", " ").split())
    return value[:96] or fallback


def devices():
    """Return real ALSA USB capture devices using stable hardware identities."""
    found = []
    for id_path in sorted(ASOUND.glob("card[0-9]*/id")):
        match = re.fullmatch(r"card(\d+)", id_path.parent.name)
        if not match:
            continue
        number = int(match.group(1))
        capture_nodes = sorted(SND.glob(f"pcmC{number}D*c"))
        usb_id_path = id_path.parent / "usbid"
        if not capture_nodes or not usb_id_path.is_file():
            continue
        try:
            card_id = re.sub(r"[^A-Za-z0-9_]", "", id_path.read_text().strip())
            vendor_product = usb_id_path.read_text().strip().lower()
            stream = id_path.parent / "stream0"
            first_line = stream.read_text(errors="replace").splitlines()[0] if stream.is_file() else ""
        except OSError:
            continue
        if not card_id or not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", vendor_product):
            continue
        identity = hashlib.sha256(
            f"{vendor_product}\0{card_id}\0{first_line}".encode("utf-8", "replace")
        ).hexdigest()[:16]
        found.append({
            "id": f"alsa-usb-{identity}",
            "label": _clean(first_line),
            "usbId": vendor_product,
            "card": number,
            "cardId": card_id,
            "device": f"plughw:CARD={card_id},DEV=0",
            "driver": "snd-usb-audio",
            "channels": 1,
            "sampleRate": 24000,
            "codec": "MP3",
            "bitrateKbps": 48,
        })
    return found


class AudioUnavailable(RuntimeError):
    pass


class LiveAudioBroadcaster:
    """Own one ALSA reader and fan its encoded output out to every browser."""

    def __init__(self):
        self._lock = threading.RLock()
        self._subscribers = set()
        self._thread = None
        self._process = None
        self._device = None
        self._started = 0.0
        self._error = ""

    def status(self):
        available = devices()
        with self._lock:
            active = bool(self._thread and self._thread.is_alive() and self._process)
            selected = dict(self._device) if self._device else (available[0] if available else None)
            return {
                "available": bool(available),
                "active": active,
                "viewers": len(self._subscribers),
                "selected": selected,
                "devices": available,
                "error": self._error,
                "uptimeSeconds": int(time.monotonic() - self._started) if active else 0,
                "recording": False,
                "privacy": "Live only; audio is not written to storage",
            }

    def subscribe(self):
        available = devices()
        if not available:
            raise AudioUnavailable("No USB capture microphone is connected")
        subscriber = queue.Queue(maxsize=48)
        with self._lock:
            self._subscribers.add(subscriber)
            if not self._thread or not self._thread.is_alive():
                self._device = available[0]
                self._error = ""
                self._started = time.monotonic()
                self._thread = threading.Thread(
                    target=self._run, daemon=True, name="live-usb-audio")
                self._thread.start()
        return subscriber

    def unsubscribe(self, subscriber):
        with self._lock:
            self._subscribers.discard(subscriber)
            if not self._subscribers and self._process:
                self._process.terminate()

    def _broadcast(self, block):
        with self._lock:
            subscribers = tuple(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(block)
            except queue.Full:
                try:
                    subscriber.get_nowait()
                    subscriber.put_nowait(block)
                except (queue.Empty, queue.Full):
                    pass

    def _run(self):
        process = None
        try:
            with self._lock:
                device = dict(self._device or {})
            ffmpeg = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
            command = [
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "alsa", "-thread_queue_size", "128",
                "-i", device["device"], "-vn", "-ac", "1", "-ar", "24000",
                "-c:a", "libmp3lame", "-b:a", "48k", "-write_xing", "0",
                "-reservoir", "0", "-id3v2_version", "0", "-flush_packets", "1",
                "-f", "mp3", "pipe:1",
            ]
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=0,
            )
            with self._lock:
                self._process = process
            while True:
                with self._lock:
                    if not self._subscribers:
                        break
                block = process.stdout.read(4096)
                if not block:
                    break
                self._broadcast(block)
            if process.poll() not in (None, 0):
                detail = process.stderr.read(512).decode("utf-8", "replace").strip()
                with self._lock:
                    self._error = _clean(detail, "USB microphone stream stopped")
        except Exception as error:
            with self._lock:
                self._error = _clean(str(error), "USB microphone stream failed")
        finally:
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            with self._lock:
                self._process = None
                self._thread = None
                self._device = None


LIVE_AUDIO = LiveAudioBroadcaster()


def status():
    return LIVE_AUDIO.status()


def subscribe():
    return LIVE_AUDIO.subscribe()


def unsubscribe(subscriber):
    LIVE_AUDIO.unsubscribe(subscriber)
