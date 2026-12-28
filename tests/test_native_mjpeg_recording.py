import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import io


PROJECT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "storage_bridge_under_test", PROJECT / "deploy/pi4/app/storage_bridge.py"
)
storage_bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(storage_bridge)


def make_jpeg(index):
    image = Image.new("RGB", (320, 240), (index % 255, 80, 180))
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=80)
    return output.getvalue()


JPEG_FRAMES = tuple(make_jpeg(index) for index in range(30))


class MJPEGHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Connection", "close")
        self.end_headers()
        index = 0
        try:
            while True:
                frame = JPEG_FRAMES[index % len(JPEG_FRAMES)]
                index += 1
                self.wfile.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(frame)).encode()
                    + b"\r\n\r\n"
                    + frame
                    + b"\r\n"
                )
                self.wfile.flush()
                time.sleep(1 / 30)
        except OSError:
            pass


class BurstyMJPEGHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for index in range(60):
                if index == 30:
                    # Simulate a one-second camera/network delivery stall.
                    time.sleep(1)
                frame = JPEG_FRAMES[index % len(JPEG_FRAMES)]
                self.wfile.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(frame)).encode()
                    + b"\r\n\r\n"
                    + frame
                    + b"\r\n"
                )
                self.wfile.flush()
                time.sleep(1 / 30)
        except OSError:
            pass


class NativeMjpegRecordingTests(unittest.TestCase):
    def test_manual_video_uses_native_stream_and_stops_cleanly(self):
        previous_state = storage_bridge.RECORDING_STATE
        previous_policy = storage_bridge.RECORDING_POLICY
        try:
            policy = storage_bridge.normalized_policy({})
            storage_bridge.RECORDING_POLICY = {"camera-a": policy}
            storage_bridge.RECORDING_STATE = {
                "camera-a": {"camera": "camera-a", **policy,
                             "manualVideo": False,
                             "manualVideoSegmentMinutes": 3,
                             "manualVideoState": "off"},
            }
            with patch.object(storage_bridge, "recorder_catalog", return_value={
                    "camera-a": {"camera": "camera-a", "stillUrl": "http://cam/frame.jpg"}}), \
                    patch.object(storage_bridge, "_native_video_endpoint", return_value={
                        "url": "http://cam/stream.mjpg",
                        "state": {"width": 1280, "height": 720,
                                  "fps": 30, "targetFps": 30},
                    }):
                started = storage_bridge.set_manual_recording("camera-a", "start", 2)
                self.assertTrue(started["cameras"][0]["manualVideo"])
                self.assertEqual(started["cameras"][0]["manualVideoSegmentMinutes"], 2)
                self.assertEqual(started["cameras"][0]["manualVideoState"], "starting")

                stopped = storage_bridge.set_manual_recording("camera-a", "stop")
                self.assertFalse(stopped["cameras"][0]["manualVideo"])
                self.assertEqual(stopped["cameras"][0]["manualVideoState"], "stopping")
                self.assertEqual(stopped["cameras"][0]["manualVideoSegmentMinutes"], 2)

                with self.assertRaisesRegex(ValueError, "1 to 5"):
                    storage_bridge.set_manual_recording("camera-a", "start", 6)
        finally:
            storage_bridge.RECORDING_STATE = previous_state
            storage_bridge.RECORDING_POLICY = previous_policy

    def test_manual_video_fails_closed_without_native_stream(self):
        previous_state = storage_bridge.RECORDING_STATE
        previous_policy = storage_bridge.RECORDING_POLICY
        try:
            policy = storage_bridge.normalized_policy({})
            storage_bridge.RECORDING_POLICY = {"camera-a": policy}
            storage_bridge.RECORDING_STATE = {
                "camera-a": {"camera": "camera-a", **policy,
                             "manualVideo": False,
                             "manualVideoSegmentMinutes": 3,
                             "manualVideoState": "off"},
            }
            with patch.object(storage_bridge, "recorder_catalog", return_value={
                    "camera-a": {"camera": "camera-a", "stillUrl": "http://cam/frame.jpg"}}), \
                    patch.object(storage_bridge, "_native_video_endpoint", return_value=None):
                with self.assertRaisesRegex(ValueError, "native camera video stream"):
                    storage_bridge.set_manual_recording("camera-a", "start", 1)
                self.assertFalse(storage_bridge.RECORDING_STATE["camera-a"]["manualVideo"])
        finally:
            storage_bridge.RECORDING_STATE = previous_state
            storage_bridge.RECORDING_POLICY = previous_policy

    def test_rejects_missing_or_invalid_stream_rate(self):
        self.assertIsNone(storage_bridge._valid_native_stream_state({"fps": 30}))
        self.assertIsNone(storage_bridge._valid_native_stream_state(
            {"width": 1440, "height": 1080, "fps": 0, "targetFps": 0}
        ))
        state = storage_bridge._valid_native_stream_state(
            {"width": 1440, "height": 1080, "fps": 29.8, "targetFps": 30}
        )
        self.assertEqual(state["fps"], 29.8)

    def test_stream_discovery_uses_selected_camera_portal_not_storage_api(self):
        storage_bridge.NATIVE_STREAM_CACHE.clear()
        storage_bridge.CFG = {"sources": [{"camera": "camera-a",
                                            "url": "http://camera-host:8098"}]}
        page = {"recorderId": "camera-a", "connected": True, "selected": True,
                "url": "http://camera-host", "liveSourceFps": 30}
        with patch.object(storage_bridge, "_camera_page_snapshot", return_value=[page]), \
                patch.object(storage_bridge, "request_json", return_value={
                    "width": 1440, "height": 1080, "fps": 30, "targetFps": 30,
                }) as request:
            endpoint = storage_bridge._native_video_endpoint("camera-a", {})
        self.assertEqual(endpoint["url"], "http://camera-host/controls/stream.mjpg")
        request.assert_called_once_with("http://camera-host/controls/video-state", timeout=1.2)

    def test_stream_discovery_uses_recorder_host_during_cold_start(self):
        storage_bridge.NATIVE_STREAM_CACHE.clear()
        storage_bridge.CFG = {"sources": [{"camera": "camera-a",
                                            "url": "http://camera-host:8098/archive"}]}
        with patch.object(storage_bridge, "_camera_page_snapshot", return_value=[]), \
                patch.object(storage_bridge, "request_json", return_value={
                    "width": 1440, "height": 1080, "fps": 30, "targetFps": 30,
                }) as request:
            endpoint = storage_bridge._native_video_endpoint(
                "camera-a", {"stillUrl": "http://camera-host/frame.jpg"}, True
            )
        self.assertEqual(endpoint["url"], "http://camera-host/controls/stream.mjpg")
        request.assert_called_once_with("http://camera-host/controls/video-state", timeout=1.2)

    def test_native_recording_uses_selected_rate_and_cfr_encoding(self):
        command = storage_bridge._native_ffmpeg_command(
            {"state": {"width": 1440, "height": 1080,
                       "fps": 2.1, "targetFps": 30}},
            Path("capture.mkv.partial"),
        )
        self.assertEqual(command[command.index("-framerate") + 1], "30")
        self.assertEqual(command[command.index("-use_wallclock_as_timestamps") + 1], "1")
        self.assertIn("setpts='if(eq(N,0),0,max(PTS-STARTPTS,PREV_OUTPTS+1))',fps=fps=30:round=near,format=yuv420p", command)
        self.assertEqual(command[command.index("-r") + 1], "30")
        self.assertEqual(command[command.index("-fps_mode") + 1], "cfr")
        self.assertEqual(command[command.index("-c:v") + 1], "h264_v4l2m2m")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "FFmpeg tools are required for the end-to-end stream test")
    def test_native_mjpeg_stream_is_recorded_at_source_rate(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MJPEGHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "native-test.mkv"
                temporary = output.with_suffix(".mkv.partial")
                stream = {"url": f"http://127.0.0.1:{server.server_port}/stream.mjpg",
                          "state": {"width": 320, "height": 240, "fps": 30.0}}
                command = storage_bridge._native_ffmpeg_command(
                    stream, temporary, encoder="libx264")
                command[0] = shutil.which("ffmpeg")
                process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                stop = threading.Event()
                state = {"lock": threading.Lock(), "frames": 0, "targetFps": 30,
                         "response": None, "error": ""}
                pump = threading.Thread(
                    target=storage_bridge._native_stream_pump,
                    args=(stream["url"], process, stop, state), daemon=True,
                )
                pump.start()
                time.sleep(3.2)
                with state["lock"]:
                    received = state["frames"]
                saved = storage_bridge.finish_native_stream(
                    process, temporary, output,
                    stop, pump, state,
                )
                self.assertTrue(saved)
                self.assertGreaterEqual(received, 80)
                probe = subprocess.run(
                    [shutil.which("ffprobe"), "-v", "error", "-count_frames",
                     "-select_streams", "v:0", "-show_entries",
                     "stream=width,height,avg_frame_rate,nb_read_frames",
                     "-of", "json", str(output)],
                    capture_output=True, text=True, timeout=10, check=True,
                )
                video = json.loads(probe.stdout)["streams"][0]
                numerator, denominator = map(int, video["avg_frame_rate"].split("/"))
                rate = numerator / denominator
                self.assertEqual((video["width"], video["height"]), (320, 240))
                self.assertGreaterEqual(rate, 28.0, probe.stdout)
                self.assertGreater(int(video.get("nb_read_frames", "0")), 80, probe.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "FFmpeg tools are required for the end-to-end timing test")
    def test_native_recording_preserves_stall_time_and_outputs_steady_target_fps(self):
        encoders = subprocess.run(
            [shutil.which("ffmpeg"), "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        if "libx264" not in encoders:
            self.skipTest("libx264 is required for this portable timing test")
        server = ThreadingHTTPServer(("127.0.0.1", 0), BurstyMJPEGHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "bursty-test.mkv"
                temporary = output.with_suffix(".mkv.partial")
                stream = {"url": f"http://127.0.0.1:{server.server_port}/stream.mjpg",
                          "state": {"width": 320, "height": 240,
                                    "fps": 30.0, "targetFps": 30}}
                command = storage_bridge._native_ffmpeg_command(
                    stream, temporary,
                    encoder=os.environ.get("TCAMERA_TEST_ENCODER", "libx264"))
                command[0] = shutil.which("ffmpeg")
                process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                           stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
                stop = threading.Event()
                state = {"lock": threading.Lock(), "frames": 0, "targetFps": 30,
                         "response": None, "error": ""}
                pump = threading.Thread(
                    target=storage_bridge._native_stream_pump,
                    args=(stream["url"], process, stop, state), daemon=True,
                )
                pump.start()
                time.sleep(3.3)
                saved = storage_bridge.finish_native_stream(
                    process, temporary, output, stop, pump, state,
                )
                self.assertTrue(saved)
                probe = subprocess.run(
                    [shutil.which("ffprobe"), "-v", "error", "-count_frames",
                     "-select_streams", "v:0", "-show_entries",
                     "stream=avg_frame_rate,nb_read_frames", "-show_entries",
                     "format=duration", "-of", "json", str(output)],
                    capture_output=True, text=True, timeout=10, check=True,
                )
                result = json.loads(probe.stdout)
                video = result["streams"][0]
                numerator, denominator = map(int, video["avg_frame_rate"].split("/"))
                rate = numerator / denominator
                duration = float(result["format"]["duration"])
                frames = int(video["nb_read_frames"])
                self.assertGreaterEqual(rate, 29.9, probe.stdout)
                self.assertGreaterEqual(duration, 3.0, probe.stdout)
                self.assertLess(duration, 4.5, probe.stdout)
                self.assertGreaterEqual(frames, 78, probe.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "FFmpeg tools are required for the slow-pipe timing test")
    def test_slow_pipe_keeps_wallclock_duration_and_outputs_target_cfr(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MJPEGHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "slow-pipe.mkv"
                temporary = output.with_suffix(".mkv.partial")
                stream = {"url": f"http://127.0.0.1:{server.server_port}/stream.mjpg",
                          "state": {"width": 320, "height": 240,
                                    "fps": 30.0, "targetFps": 30}}
                command = storage_bridge._native_ffmpeg_command(
                    stream, temporary, encoder="libx264")
                command[0] = shutil.which("ffmpeg")
                process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                           stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
                raw_stdin = process.stdin

                class ThrottledInput:
                    def write(self, frame):
                        time.sleep(.05)
                        return raw_stdin.write(frame)

                    @staticmethod
                    def flush():
                        raw_stdin.flush()

                    @staticmethod
                    def close():
                        raw_stdin.close()

                process.stdin = ThrottledInput()
                stop = threading.Event()
                state = {"lock": threading.Lock(), "frames": 0, "targetFps": 30,
                         "response": None, "error": ""}
                pump = threading.Thread(
                    target=storage_bridge._native_stream_pump,
                    args=(stream["url"], process, stop, state), daemon=True,
                )
                pump.start()
                time.sleep(3.1)
                with state["lock"]:
                    sent_frames = state.get("outputFrames", 0)
                saved = storage_bridge.finish_native_stream(
                    process, temporary, output, stop, pump, state,
                    expected_duration=3.0, target_fps=30,
                )
                self.assertTrue(saved)
                self.assertLess(sent_frames, 90, sent_frames)
                timing = storage_bridge._recorded_video_timing(output)
                self.assertIsNotNone(timing)
                self.assertGreaterEqual(timing["duration"], 2.5, timing)
                self.assertLess(timing["duration"], 4.2, timing)
                self.assertEqual(timing["fps"], 30.0, timing)
                self.assertGreaterEqual(timing["frames"], 80, timing)
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

    def test_slow_encoder_writes_never_catch_up_with_back_to_back_frames(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MJPEGHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        class SlowInput:
            def __init__(self):
                self.write_times = []

            def write(self, _frame):
                self.write_times.append(time.monotonic())
                time.sleep(.08)

            @staticmethod
            def flush():
                pass

        class Process:
            def __init__(self):
                self.stdin = SlowInput()

        stop = threading.Event()
        state = {"lock": threading.Lock(), "frames": 0, "targetFps": 30,
                 "response": None, "error": ""}
        process = Process()
        try:
            pump = threading.Thread(
                target=storage_bridge._native_stream_pump,
                args=(f"http://127.0.0.1:{server.server_port}/stream.mjpg",
                      process, stop, state), daemon=True,
            )
            pump.start()
            time.sleep(.65)
            stop.set()
            pump.join(timeout=3)
            intervals = [b - a for a, b in zip(process.stdin.write_times,
                                                process.stdin.write_times[1:])]
            self.assertGreaterEqual(len(intervals), 3)
            # The 80-ms write is the backpressure. Do not add another
            # 33-ms frame period afterward; also never send catch-up bursts.
            self.assertTrue(all(interval >= .075 for interval in intervals), intervals)
            self.assertLess(sum(intervals) / len(intervals), .105, intervals)
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

    def test_output_validation_rejects_accelerated_or_low_rate_clip(self):
        good = {"streams": [{"avg_frame_rate": "30/1",
                              "nb_read_packets": "3000"}],
                "format": {"duration": "100.000"}}
        short = {"streams": [{"avg_frame_rate": "30/1",
                               "nb_read_packets": "767"}],
                 "format": {"duration": "25.566"}}
        low_rate = {"streams": [{"avg_frame_rate": "8/1",
                                  "nb_read_packets": "800"}],
                    "format": {"duration": "100.000"}}

        def ffprobe_result(payload):
            return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

        with patch.object(storage_bridge.subprocess, "run",
                          return_value=ffprobe_result(good)):
            self.assertTrue(storage_bridge._recorded_video_matches("clip.mkv", 100, 30))
        with patch.object(storage_bridge.subprocess, "run",
                          return_value=ffprobe_result(short)):
            self.assertFalse(storage_bridge._recorded_video_matches("clip.mkv", 100, 30))
        with patch.object(storage_bridge.subprocess, "run",
                          return_value=ffprobe_result(low_rate)):
            self.assertFalse(storage_bridge._recorded_video_matches("clip.mkv", 100, 30))


if __name__ == "__main__":
    unittest.main()
