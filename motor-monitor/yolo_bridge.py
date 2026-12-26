"""Same-origin, fixed-route adapter for YOLO Live's Camera Wall."""
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import logging
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep, time

from status_gpio import RED_LED_STATUS_FILE

HOME = Path.home()
PYTHON = HOME / "yolo-env/bin/python"
WALL = HOME / "yolo-live/camera_wall.py"
MODELS = {"0": "yolo11n.pt", "2": "ppe-best.pt"}
COMMAND = re.compile(r"/api/yolo/(local|wall)/(streams|enable|detect|off)/(0|2)(?:/([0-9a-f]{32}))?")
MAX_FRAME = 2 * 1024 * 1024


def read_led():
    try:
        report = json.loads(RED_LED_STATUS_FILE.read_text())
        if 0 < report["valid_until"] - time() <= 6:
            return report["red_led_on"], report["motor_alert"]
    except (OSError, TypeError, KeyError, ValueError):
        pass
    return None, None


class PrivateConnection(HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def request_json(conn, path, method="GET"):
    with closing(conn):
        conn.request(method, path)
        with conn.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ValueError("Camera Wall returned an unexpected response")
            return json.loads(response.read(256 * 1024))


def relay_frames(response, client, camera):
    """Forward only complete JPEG packets. Stop at EOF, disconnect or a lost camera."""
    while True:
        header = response.read(8)
        if len(header) != 8:
            return
        index, size = struct.unpack("!II", header)
        if index != int(camera) or not 0 < size <= MAX_FRAME:
            return
        jpeg = response.read(size)
        if len(jpeg) != size or not jpeg.startswith(b"\xff\xd8"):
            return
        client.write(header + jpeg)


class YoloBridge:
    def __init__(self):
        self.lock = Lock()
        self.tmp = TemporaryDirectory(prefix="motor-yolo-")
        self.path = str(Path(self.tmp.name) / "wall.sock")
        self.worker = None

    def close(self):
        with self.lock:
            if self.worker and self.worker.poll() is None:
                self.worker.terminate()
                try:
                    self.worker.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.worker.kill()
                    self.worker.wait()
            self.tmp.cleanup()

    def connection(self, mode, timeout, start=False):
        if mode == "wall":
            return HTTPConnection("127.0.0.1", 8502, timeout=timeout)
        with self.lock:
            path = Path(self.path)
            if self.worker is None or self.worker.poll() is not None:
                if not start:
                    raise OSError("No active camera session")
                path.unlink(missing_ok=True)
                # Do not pass the monitor's cloud credentials to the model process.
                env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "XDG_RUNTIME_DIR") if k in os.environ}
                env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="2", YOLO_OFFLINE="true")
                self.worker = subprocess.Popen(
                    [str(PYTHON), "-B", "-u", str(Path(__file__).with_name("yolo_worker.py")), self.path],
                    cwd=WALL.parent, env=env, stdin=subprocess.DEVNULL,
                )
                deadline = monotonic() + 15
                while not path.exists():
                    if self.worker.poll() is not None or monotonic() >= deadline:
                        raise OSError("Camera worker failed to start")
                    sleep(0.05)
        return PrivateConnection(self.path, timeout)

    def status(self):
        # A separately started Camera Wall owns its hardware. Never launch it
        # automatically or silently switch an open session between backends.
        try:
            signal = request_json(self.connection("wall", 0.75), "/gpio27")
            if not isinstance(signal, dict) or type(signal.get("stop_requested")) is not bool:
                raise ValueError("Not Camera Wall")
            cameras = request_json(self.connection("wall", 1), "/cameras")
            if not isinstance(cameras, dict):
                raise ValueError("Invalid camera list")
            mode = "wall"
        except (HTTPException, OSError, ValueError):
            mode = "local"
            led, motor = read_led()
            signal = {"stop_requested": None, "red_led_on": led, "ppe_led_gpio": 17, "motor_alert": motor,
                      "ppe_violation": False, "output_available": True}
            worker = self.worker
            if worker is not None and worker.poll() is None:
                try:
                    local = request_json(PrivateConnection(self.path, 0.75), "/gpio27")
                    signal.update(local)
                except (HTTPException, OSError, ValueError):
                    signal.update(output_available=False, ppe_violation=None)
            cameras = {}
            for index in MODELS:
                if Path("/dev/video" + index).exists():
                    try:
                        cameras[index] = Path("/sys/class/video4linux/video" + index + "/name").read_text().strip()
                    except OSError:
                        cameras[index] = "USB camera"
        return {
            "mode": mode, "ready": mode == "wall" or (PYTHON.is_file() and WALL.is_file()),
            "cameras": {i: cameras[i] for i in MODELS if i in cameras},
            "weights": {i: (HOME / "models" / name).is_file() for i, name in MODELS.items()},
            "signals": {k: signal.get(k) for k in ("stop_requested", "level", "ppe_violation", "output_available",
                                                     "ppe_led_gpio", "red_led_on", "motor_alert")},
        }

    def action(self, handler, path):
        match = COMMAND.fullmatch(path)
        if not match:
            return handler.history_json(404, {"error": "Unknown camera action."}, True)
        mode, action, index, key = match.groups()
        if bool(key) != (action in ("off", "detect")) or handler.headers.get("Transfer-Encoding") or (
                handler.headers.get("Content-Length", "0") != "0"):
            return handler.history_json(400, {"error": "Invalid camera request."}, True)
        if action in ("enable", "detect") and handler.headers.get("X-Camera-Output") != "confirmed":
            return handler.history_json(403, {"error": "Confirm Camera Wall outputs first."}, True)
        endpoint = f"/{action}/{index}" + (f"/{key}" if key else "")
        streaming = action == "streams"
        sent = False
        try:
            if action == "enable" and not (HOME / "models" / MODELS[index]).is_file():
                raise ValueError("Missing model")
            conn = self.connection(mode, 100 if action == "detect" else 8, start=streaming)
            if streaming:
                with closing(conn):
                    conn.request("GET", endpoint)
                    with conn.getresponse() as response:
                        if response.status != 200 or response.headers.get_content_type() != "application/octet-stream":
                            raise ValueError("Invalid stream")
                        handler.connection.settimeout(8)
                        handler.send_response(200)
                        handler.send_header("Content-Type", "application/octet-stream")
                        handler.send_header("Cache-Control", "no-store")
                        handler.send_header("X-Content-Type-Options", "nosniff")
                        handler.end_headers()
                        sent = True
                        relay_frames(response, handler.wfile, index)
            else:
                result = request_json(conn, endpoint, "POST")
                if action == "enable" and (not isinstance(result, str) or not re.fullmatch("[0-9a-f]{32}", result)):
                    raise ValueError("Invalid session")
                if action == "detect" and not isinstance(result, list):
                    raise ValueError("Invalid detection")
                handler.history_json(200, result, True)
        except (OSError, HTTPException, ValueError):
            if not sent:
                logging.warning("YOLO Live %s failed for video%s (%s)", action, index, mode)
                handler.history_json(503, {"error": "Camera or detector unavailable. Check the feed and retry."}, True)

