"""Motor maintenance dashboard and its loopback sample receiver."""

import argparse
from collections import deque
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import logging
from math import isfinite
import os
from pathlib import Path
import socket
import sqlite3
from tempfile import SpooledTemporaryFile
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit

from collector_feed import FEED_PORT, FRAME, MAGIC, MAX_FRAMES
from current_calibration import CalibrationError, CurrentCalibration, EMPTY_STATUS
from features import CURRENT, FEATURE_COLUMNS, SENSORS, WINDOW_SECONDS, FeatureStream
from forecast import ARCHIVE_HORIZON_SECONDS, HISTORY_WINDOWS, LIVE_SECONDS, forecast_thresholds
from history_capture import HistoryCapture
from history_http import history_result, read_range, training_csv
from history_store import HistoryStore, SupabaseClient
from inference import load_model
from lab import ACTIONS, Lab
from operating_mode import RESUME_WINDOWS, RUNNING_CURRENT_A
from status_gpio import StatusGPIO
from yolo_bridge import YoloBridge


ROOT = Path(__file__).resolve().parent
UTC = timezone.utc
STEP = timedelta(seconds=WINDOW_SECONDS)
RAW_STALE_SECONDS = 3
MODEL_STALE_SECONDS = 13
LIVE_WINDOWS = LIVE_SECONDS // WINDOW_SECONDS
READING_FIELDS = ("temperature_c", "sound_relative_db", "current_a_dc", "acceleration_magnitude_m_s2")
ARCHIVE_INVALID_FLAGS = {
    "missing_sensor", "invalid_sensor", "suspect_temperature", "timestamp_gap",
    "insufficient_coverage", "insufficient_sensor_data",
}
STATIC = {
    "/yolo": ("yolo.html", "text/html; charset=utf-8"),
    "/yolo.js": ("yolo.js", "text/javascript; charset=utf-8"),
    "/yolo.css": ("yolo.css", "text/css; charset=utf-8"),
    "/removal.js": ("removal.js", "text/javascript; charset=utf-8"),
    "/recording": ("recording.html", "text/html; charset=utf-8"),
    "/training": ("training.html", "text/html; charset=utf-8"),
    "/lab.js": ("lab.js", "text/javascript; charset=utf-8"),
    "/lab.css": ("lab.css", "text/css; charset=utf-8"),
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/history": ("history.html", "text/html; charset=utf-8"),
    "/history.js": ("history.js", "text/javascript; charset=utf-8"),
}


class MotorState:
    def __init__(self, warning, alert):
        self.warning = warning
        self.alert = alert
        self.reset()

    def reset(self):
        self.state = "Normal"
        self.moderate = self.severe = self.recovery = 0

    def update(self, score):
        self.moderate = self.moderate + 1 if score >= self.warning else 0
        self.severe = self.severe + 1 if score >= self.alert else 0
        if self.state == "Alert":
            self.recovery = self.recovery + 1 if score < self.alert * 0.90 else 0
            if self.recovery >= 2:
                self.state = "Warning" if score >= self.warning * 0.90 else "Normal"
                self.recovery = 0
        elif self.severe >= 3:
            self.state = "Alert"
            self.recovery = 0
        elif self.state == "Warning":
            self.recovery = self.recovery + 1 if score < self.warning * 0.90 else 0
            if self.recovery >= 2:
                self.state = "Normal"
                self.recovery = 0
        elif self.moderate >= 2:
            self.state = "Warning"
            self.recovery = 0
        return self.state


class LiveMonitor:
    def __init__(self, model, capture=None, calibration=None):
        self.capture = capture
        self.calibration = calibration
        self.calibration_lock = Lock()
        self.current_zero_changed = Event()
        self.features = FeatureStream()
        self.score_history = deque(maxlen=LIVE_WINDOWS)
        # Include both endpoints when the chart covers an entire day.
        self.rows = deque(maxlen=LIVE_WINDOWS + 1)
        self.batch_lock = Lock()
        self.lock = Lock()
        self.last_received = None
        self.last_window = None
        self.idle = True
        self.running_windows = 0
        self.reading = None
        self.validate_model(model)
        self.switch_model(model, {"id": "live.npz", "label": "Default model"})
        self.default_thresholds = self.thresholds

    @staticmethod
    def validate_model(model):
        if tuple(model.feature_names) != FEATURE_COLUMNS or model.window_seconds != WINDOW_SECONDS:
            raise ValueError("Model features and sampling step must match the live feature pipeline.")

    def switch_model(self, model, identity):
        # Swap between batches. Raw sensor processing and recording continue uninterrupted.
        with self.batch_lock, self.lock:
            self.model = model
            self.active_model = identity
            self.thresholds = {"warning": model.warning_threshold, "alert": model.alert_threshold}
            self.empty_forecasts = forecast_thresholds([], datetime.now(UTC), self.thresholds)
            self.state = MotorState(model.warning_threshold, model.alert_threshold)
            self.feature_history = deque(maxlen=model.sequence_windows)
            self.score_history.clear()
            self.rows.clear()
            self.run_seconds = 0

    def clear_sequence(self):
        self.feature_history.clear()
        self.score_history.clear()
        self.state.reset()

    def reset_signal_history(self):
        self.last_window = None
        self.run_seconds = 0
        self.features = FeatureStream()
        self.idle = True
        self.running_windows = 0
        self.clear_sequence()
        if self.capture is not None:
            self.capture.discard_window()

    def finish_window(self, window):
        timestamp = window["timestamp_utc"]
        if self.last_window is None or timestamp - self.last_window != STEP:
            self.clear_sequence()
            self.running_windows = 0
            if self.last_window is not None:
                self.run_seconds = 0
                self.idle = True
        self.last_window = timestamp
        current = window["current_median_a"]
        was_idle = self.idle
        if current is None or current < RUNNING_CURRENT_A:
            self.idle = True
            self.running_windows = 0
            self.run_seconds = 0
        else:
            if "timestamp_gap" in window["quality_flags"].split(";"):
                self.run_seconds = 0
            self.run_seconds = min(LIVE_SECONDS, self.run_seconds + WINDOW_SECONDS)
            if self.idle:
                self.running_windows += 1
                self.idle = self.running_windows < RESUME_WINDOWS

        row = {
            "timestamp_utc": timestamp.isoformat(), "score": None, "state": None,
            "quality_flags": window["quality_flags"], "forecasts": self.empty_forecasts,
            "run_seconds": self.run_seconds, "lookback_seconds": 0,
        }
        if current is None:
            self.clear_sequence()
            row.update(mode="unavailable", reason="A usable DC current reading is needed to determine motor status.")
        elif current < RUNNING_CURRENT_A:
            self.clear_sequence()
            reason = "Negative DC current is treated as sensor noise while the motor is off." if current < 0 else "DC current is below the motor's running range."
            row.update(mode="motor_off", reason=reason + " Scoring and forecasts are paused.")
        elif self.idle:
            self.clear_sequence()
            row.update(mode="low_current", reason=f"Confirming running current. Scoring needs {RESUME_WINDOWS} consecutive windows at +{RUNNING_CURRENT_A:.2f} A or higher.")
        elif was_idle:
            self.clear_sequence()
            self.features = FeatureStream()
            self.last_window = None
            row.update(mode="warming_up", reason="Running current returned. Collecting a fresh motor history.")
        elif not window["eligible"]:
            self.clear_sequence()
            flags = window["quality_flags"].split(";")
            if "temperature_history" in flags:
                row.update(mode="warming_up", reason="Collecting temperature history for the first motor score.")
            else:
                row.update(mode="unavailable", reason="Waiting for a complete window of usable sensor readings.")
        else:
            self.feature_history.append([window[name] for name in FEATURE_COLUMNS])
            remaining = self.model.sequence_windows - len(self.feature_history)
            if remaining:
                row.update(mode="warming_up", reason=f"Collecting {remaining * WINDOW_SECONDS} more seconds of model history.")
            else:
                score, reason = self.model.score(list(self.feature_history))
                self.score_history.append(score)
                row.update(score=score, state=self.state.update(score), mode="scored", reason=reason,
                           lookback_seconds=len(self.score_history) * WINDOW_SECONDS,
                           forecasts=forecast_thresholds(self.score_history, timestamp, self.thresholds,
                                                         horizon_seconds=self.run_seconds, retain_offsets=True))
        with self.lock:
            self.rows.append(row)
            if self.reading is not None:
                self.reading["vibration_dynamic_rms"] = window["vibration_dynamic_rms"]
        if self.capture is not None:
            quality_flags = window["quality_flags"].split(";")
            if (not was_idle and row["mode"] in {"warming_up", "scored"}
                    and ARCHIVE_INVALID_FLAGS.isdisjoint(quality_flags)):
                # History and CSVs retain their existing one-minute fit and two-minute horizon.
                archived = {k: v for k, v in row.items() if k not in ("run_seconds", "lookback_seconds")}
                archived.update(model=self.active_model, thresholds=self.thresholds)
                if row["mode"] == "scored":
                    recent = [self.score_history[-i] for i in range(min(HISTORY_WINDOWS, len(self.score_history)), 0, -1)]
                    archived["forecasts"] = forecast_thresholds(
                        recent, timestamp, self.thresholds, horizon_seconds=ARCHIVE_HORIZON_SECONDS)
                self.capture.complete_window(timestamp - STEP, timestamp, archived, window)
            else:
                self.capture.discard_window()

    def receive_batch(self, packet):
        if not packet.startswith(MAGIC):
            return
        frames = packet[len(MAGIC):]
        if not frames or len(frames) % FRAME.size or len(frames) > MAX_FRAMES * FRAME.size:
            return
        with self.batch_lock:
            self._receive_frames(frames)

    def _receive_frames(self, frames):
        if self.current_zero_changed.is_set():
            self.current_zero_changed.clear()
            self.reset_signal_history()
        if self.last_received is not None:
            latest_stamp = FRAME.unpack_from(frames, len(frames) - FRAME.size)[0]
            now_us = round(datetime.now(UTC).timestamp() * 1_000_000)
            tolerance_us = RAW_STALE_SECONDS * 1_000_000
            if self.last_received > now_us + tolerance_us and abs(latest_stamp - now_us) <= tolerance_us:
                logging.info("Pi clock moved backwards. Starting a new live history.")
                self.last_received = None
                self.reset_signal_history()
                with self.lock:
                    self.rows.clear()
                    self.reading = None

        newest = None
        for timestamp_us, *values in FRAME.iter_unpack(frames):
            if self.last_received is not None and timestamp_us <= self.last_received:
                continue
            stamp = datetime.fromtimestamp(timestamp_us / 1_000_000, UTC)
            self.last_received = timestamp_us
            readings = {name: value if isfinite(value) else None for name, value in zip(SENSORS, values)}
            stream = self.features
            window = stream.push(stamp, readings)
            if window is not None:
                self.finish_window(window)
                if self.features is not stream:
                    self.features.push(stamp, readings)
            current = readings[CURRENT]
            if (self.capture is not None and not self.idle and current is not None and current >= RUNNING_CURRENT_A
                    and all(value is not None for value in readings.values())):
                self.capture.stage_sample(timestamp_us, values)
            newest = {name: readings[name] for name in READING_FIELDS}
            newest["required_missing"] = any(readings[name] is None for name in SENSORS[:-1])
            newest["timestamp_utc"] = stamp.isoformat()
        if newest is not None:
            with self.lock:
                newest["vibration_dynamic_rms"] = self.reading.get("vibration_dynamic_rms") if self.reading else None
                self.reading = newest

    def snapshot(self, *, include_history=True, after=None):
        now = datetime.now(UTC)
        rows, incremental = [], False
        with self.lock:
            active_model, thresholds, forecasts = self.active_model, self.thresholds, self.empty_forecasts
            readings = dict(self.reading) if self.reading is not None else None
            last = self.rows[-1] if self.rows else None
            if include_history:
                cutoff = (now - timedelta(seconds=LIVE_SECONDS)).isoformat()
                while self.rows and self.rows[0]["timestamp_utc"] < cutoff:
                    self.rows.popleft()
                # Normal polls copy at most one new row. Reconnects with an expired
                # cursor (or a restarted monitor) receive a fresh complete series.
                for row in reversed(self.rows):
                    if row["timestamp_utc"] == after:
                        incremental = True
                        break
                    rows.append(row)
            first = self.rows[0]["timestamp_utc"] if self.rows else None
        rows.reverse()

        latest = readings["timestamp_utc"] if readings else None
        age = (now - datetime.fromisoformat(latest)).total_seconds() if latest else None
        missing = readings.pop("required_missing") if readings else False
        if age is None:
            status, label = "waiting", "Waiting for Raspberry Pi collector data"
        elif not -1 <= age <= RAW_STALE_SECONDS:
            status, label = "stale", "Collector data is stale"
        else:
            status, label = "live", "Raspberry Pi collector live"

        motor = dict(state=None, score=None, mode="warming_up", timestamp_utc=None,
                     quality_flags="", reason="Collecting the first live model window.")
        if status != "live":
            motor.update(mode="unavailable", reason=label)
        elif missing and (readings["current_a_dc"] is None or not last or last["mode"] != "motor_off"):
            motor.update(mode="unavailable", reason="A required motor sensor is currently unavailable.")
        elif last and (now - datetime.fromisoformat(last["timestamp_utc"])).total_seconds() <= MODEL_STALE_SECONDS:
            motor = {key: last[key] for key in motor}
            forecasts = last["forecasts"]

        calibration = self.calibration.snapshot() if self.calibration is not None else EMPTY_STATUS.copy()
        current = readings["current_a_dc"] if readings else None
        calibration["available"] = (calibration["available"] and status == "live" and motor["mode"] == "motor_off"
                                    and current is not None and current < RUNNING_CURRENT_A)
        return {
            "generated_at": now.isoformat(),
            "source": {"status": status, "label": label, "latest_utc": latest,
                       "age_seconds": round(max(0, age), 2) if age is not None else None},
            "reading": readings, "motor": motor, "thresholds": thresholds, "current_calibration": calibration,
            "active_model": active_model,
            "forecast_settings": {"lookback_seconds": last["lookback_seconds"] if last else 0,
                                  "horizon_seconds": last["run_seconds"] if last else 0,
                                  "history_seconds": LIVE_SECONDS},
            "forecasts": forecasts, "rows": rows, "incremental": incremental, "first_utc": first,
        }


def receive_samples(feed, monitor, stop):
    while not stop.is_set():
        try:
            packet, _ = feed.recvfrom(4096)
        except socket.timeout:
            continue
        except OSError:
            if not stop.is_set():
                logging.exception("Live sample socket stopped")
            break
        try:
            monitor.receive_batch(packet)
        except (ValueError, OverflowError, OSError, FloatingPointError):
            logging.exception("Rejected a live sample batch")


class LiveServer(ThreadingHTTPServer):
    def service_actions(self):
        if not self.receiver.is_alive():
            raise RuntimeError("Live sample receiver stopped")
        if self.status_gpio is not None:
            self.status_gpio.update(self.monitor.snapshot(include_history=False)["motor"])
        if self.monitor.capture is not None:
            self.monitor.capture.discard_if_idle()


def live_json(data, compressed):
    """Encode a full-day refresh in small batches to limit peak memory on the Pi."""
    def encode(value):
        return json.dumps(value, allow_nan=False, separators=(",", ":")).encode()

    if not compressed:
        return encode(data)
    rows = data["rows"]
    result = BytesIO()
    with gzip.GzipFile(fileobj=result, mode="wb", compresslevel=1) as stream:
        stream.write(encode({k: v for k, v in data.items() if k != "rows"})[:-1] + b',"rows":[')
        for i in range(0, len(rows), 128):
            if i:
                stream.write(b",")
            stream.write(encode(rows[i:i+128])[1:-1])
        stream.write(b"]}")
    return result.getvalue()


class MaintenanceDashboard(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond(True)

    def do_HEAD(self):
        self.respond(False)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path != "/api/current-calibration" and path not in ACTIONS and not path.startswith("/api/yolo/"):
            self.history_json(404, {"error": "Unknown dashboard action."}, True)
            return
        local_ip, local_port = self.connection.getsockname()[:2]
        expected_host = f"{local_ip}:{local_port}"
        allowed_hosts = {expected_host}
        if local_ip == "127.0.0.1":
            allowed_hosts.add(f"localhost:{local_port}")
        host = self.headers.get("Host")
        if host not in allowed_hosts or self.headers.get("Origin") != f"http://{host}":
            self.history_json(403, {"error": "Open the motor dashboard using its local IP address."}, True)
            return
        if path.startswith("/api/yolo/"):
            self.server.yolo.action(self, path)
            return
        if path in ACTIONS:
            self.server.lab.action(self, path)
            return
        length = self.headers.get("Content-Length", "")
        if (self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding")
                or not length.isascii() or not length.isdecimal() or len(length) > 2 or not 2 <= int(length) <= 32):
            self.history_json(400, {"error": "Expected an empty JSON calibration request."}, True)
            return
        try:
            self.connection.settimeout(2)
            if json.loads(self.rfile.read(int(length))) != {}:
                raise ValueError("Nonempty request")
        except (ValueError, OSError):
            self.history_json(400, {"error": "Expected an empty JSON calibration request."}, True)
            return
        self.connection.settimeout(None)
        monitor = self.server.monitor
        if not monitor.calibration_lock.acquire(blocking=False):
            self.history_json(409, {"error": "Zero calibration is already running."}, True)
            return
        try:
            if not monitor.snapshot(include_history=False)["current_calibration"]["available"]:
                raise CalibrationError(409, "Stop the motor and wait for a fresh current reading before setting zero.")
            status = monitor.calibration.read(apply=True)
            monitor.current_zero_changed.set()
        except CalibrationError as error:
            self.history_json(error.status, {"error": str(error)}, True)
        else:
            self.history_json(200, status, True)
        finally:
            monitor.calibration_lock.release()

    def respond(self, include_body):
        route = urlsplit(self.path)
        path = route.path
        compressed = False
        if path == "/api/yolo/status":
            self.history_json(200, self.server.yolo.status(), include_body)
            return
        if path in ("/api/recordings", "/api/training") or path.startswith(("/api/recordings/", "/api/training/")):
            self.server.lab.respond(self, path, include_body)
            return
        if path == "/api/live":
            cursor = parse_qs(route.query).get("after", [None])[0]
            data = self.server.monitor.snapshot(after=cursor)
            compressed = len(data["rows"]) > 25 and "gzip" in self.headers.get("Accept-Encoding", "")
            body = live_json(data, compressed)
            status, media = 200, "application/json; charset=utf-8"
        elif path in ("/api/history", "/api/history/training.csv", "/api/history/sync"):
            self.respond_history(route, include_body)
            return
        elif path in STATIC:
            filename, media = STATIC[path]
            body, status = (ROOT / "static" / filename).read_bytes(), 200
        else:
            status, media, body = 404, "text/plain; charset=utf-8", b"Page not found\n"
        self.send_response(status)
        self.send_header("Content-Type", media)
        if path == "/api/live":
            self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        if include_body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def log_message(self, *_):
        pass

    def respond_history(self, route, include_body):
        store = self.server.history
        if store is None:
            self.history_json(503, {"error": "History recording is disabled."}, include_body)
            return
        try:
            if route.path == "/api/history/sync":
                info = {"pending_batches": store.pending_count(), "supabase_configured": store.cloud is not None,
                        "dropped_samples": self.server.monitor.capture.dropped}
                self.history_json(200, info, include_body)
                return
            is_training = route.path.endswith(".csv")
            start, end = read_range(route.query, timedelta(minutes=15) if is_training else timedelta(days=1))
            if not is_training:
                self.history_json(200, history_result(store, start, end, self.server.monitor.default_thresholds), include_body)
                return
            with SpooledTemporaryFile(max_size=256 * 1024, mode="w+b") as attachment:
                for block in training_csv(store, start, end):
                    attachment.write(block)
                size = attachment.tell()
                attachment.seek(0)
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", "attachment; filename=motor-training.csv")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                if include_body:
                    while True:
                        data = attachment.read(64 * 1024)
                        if not data:
                            break
                        self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as error:
            self.history_json(400 if isinstance(error, ValueError) else 503, {"error": str(error)}, include_body)

    def history_json(self, status, payload, include_body):
        body = json.dumps(payload, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass


def open_history(path):
    if path is None:
        return None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = [os.getenv(key) for key in
                ("SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "MOTOR_HISTORY_DEVICE", "MOTOR_HISTORY_DEVICE_TOKEN")]
    cloud = SupabaseClient(*settings) if all(settings) else None
    return HistoryStore(path, cloud=cloud)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--feed-port", type=int, default=FEED_PORT)
    parser.add_argument("--model", type=Path, default=ROOT / "model.npz")
    parser.add_argument("--status-gpio", metavar="CHIP", help="Enable active-high status outputs on a GPIO chip")
    parser.add_argument("--history-db", type=Path, help="Path for durable local history and pending uploads")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)

    history = open_history(args.history_db)
    capture = HistoryCapture(history) if history is not None else None
    calibration = CurrentCalibration()
    monitor = LiveMonitor(load_model(args.model), capture=capture, calibration=calibration)
    lab = Lab(args.model)
    lab.restore(monitor)
    stop = Event()
    with ExitStack() as stack:
        feed = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        if capture is not None:
            stack.enter_context(capture)
        status_gpio = stack.enter_context(StatusGPIO(args.status_gpio) if args.status_gpio else nullcontext())
        feed.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
        feed.bind(("127.0.0.1", args.feed_port))
        feed.settimeout(0.5)
        with LiveServer((args.host, args.port), MaintenanceDashboard) as server:
            server.monitor = monitor
            server.lab = lab
            server.yolo = YoloBridge()
            stack.callback(server.yolo.close)
            server.status_gpio = status_gpio
            server.history = history
            worker = Thread(target=receive_samples, args=(feed, monitor, stop), daemon=True)
            server.receiver = worker
            calibration_worker = Thread(target=calibration.poll, args=(stop,), daemon=True)
            worker.start()
            calibration_worker.start()
            print(f"Motor maintenance dashboard listening on http://{args.host}:{args.port}/", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                server.lab.cancel()
                worker.join(timeout=2)
                calibration_worker.join(timeout=1)


if __name__ == "__main__":
    main()
