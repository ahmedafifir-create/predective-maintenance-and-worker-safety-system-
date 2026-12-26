"""Run Camera Wall privately with independent relay and PPE outputs."""
import json
import logging
import os
from pathlib import Path
import signal
import socketserver
import sys
import threading
import time

sys.path.insert(0, str(Path.home() / "yolo-live"))
import camera_wall as wall


class CameraOutputs:
    """Claim GPIO27 only on explicit detection enable. GPIO17 belongs to StatusGPIO."""

    def __init__(self):
        self.lock = threading.Lock()
        self.line = None
        self.set_stop = None
        self.ppe_published = False
        self.channels = {
            wall.RESTRICTED_CAMERA: wall.DetectionOutput(self.write_relay),
            wall.PPE_CAMERA: wall.DetectionOutput(self.write_ppe),
        }

    def prepare(self, index):
        with self.lock:
            if index == wall.RESTRICTED_CAMERA and self.line is None:
                self.line, self.set_stop = wall.claim_output_line(
                    wall.RELAY_GPIO, active_low=True, consumer="Motor Monitor restricted zone")
            if index == wall.PPE_CAMERA and wall.shared_red_led_status()[0] is None:
                raise OSError("Motor Monitor LED output unavailable")

    def write_relay(self, active):
        with self.lock:
            if self.set_stop:
                self.set_stop(active)

    def write_ppe(self, active):
        # Renew the original four-second lease while any viewer sees a violation.
        if active or self.ppe_published:
            wall.publish_ppe_warning(active)
            self.ppe_published = active

    def status(self):
        requested = None
        with self.lock:
            if self.line is not None:
                from gpiod.line import Value
                requested = self.line.get_value(wall.RELAY_GPIO) == Value.ACTIVE
        return {
            "stop_requested": requested,
            "level": None if requested is None else ("LOW" if requested else "HIGH"),
            "ppe_violation": self.channels[wall.PPE_CAMERA].active(),
        }

    def close(self):
        for channel in self.channels.values():
            try:
                channel.close()
            except OSError:
                logging.exception("Could not clear Camera Wall output")
        with self.lock:
            if self.line is not None:
                self.line.release()
                self.line = self.set_stop = None


class Handler(wall.Handler):
    def log_message(self, *_):
        # The original HTTP handler logs paths containing detection session IDs.
        pass

    def do_GET(self):
        if self.path == "/gpio27":
            return self.reply(json.dumps(self.server.outputs.status()).encode(), "application/json")
        super().do_GET()

    def do_POST(self):
        parts = self.path.strip("/").split("/")
        if parts[0] in ("enable", "detect"):
            index = int(parts[1])
            if parts[0] == "detect" and not wall.detection_outputs[index].enabled(parts[2]):
                return self.send_error(409, "Session expired")
            with wall.registry_lock:
                feed = wall.feeds.get(index)
            if not feed or not feed.users or feed.error or time.monotonic() - feed.captured_at > 1:
                return self.send_error(503, "Waiting for video")
            if parts[0] == "enable":
                try:
                    self.server.outputs.prepare(index)
                except (OSError, ImportError, ValueError):
                    logging.exception("Cannot initialize detection output for camera %d", index)
                    return self.send_error(503, "Camera output unavailable")
        super().do_POST()


class Worker(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.outputs = None
        super().__init__(path, Handler)
        self.outputs = CameraOutputs()
        wall.detection_outputs = self.outputs.channels
        self.last_activity = time.monotonic()
        self.lock = threading.Lock()
        self.requests = 0

    def process_request_thread(self, request, client_address):
        with self.lock:
            self.requests += 1
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.lock:
                self.requests -= 1
                # Status polling must not keep the model process alive after video stops.
                if wall.feeds:
                    self.last_activity = time.monotonic()

    def server_close(self):
        try:
            super().server_close()
        finally:
            if self.outputs is not None:
                self.outputs.close()
                self.outputs = None

    def run(self):
        self.timeout = 2
        parent = os.getppid()
        while os.getppid() == parent:
            self.handle_request()
            with self.lock:
                if not self.requests and time.monotonic() - self.last_activity > 30:
                    return


def main(path):
    def shutdown(*_):
        raise SystemExit
    signal.signal(signal.SIGTERM, shutdown)
    with Worker(path) as server:
        server.run()


if __name__ == "__main__":
    main(sys.argv[1])

