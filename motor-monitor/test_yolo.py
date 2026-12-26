"""Run with ~/yolo-env/bin/python -B -m unittest -v test_yolo on the Pi.

Real Camera Wall handler and USB-independent fixtures. Never claims GPIO or opens a camera.
"""
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import struct
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

import monitor
import status_gpio
from yolo_bridge import YoloBridge, PrivateConnection, relay_frames, request_json
from yolo_worker import CameraOutputs, Worker, wall
import detection_relay

sys.path.append("/usr/lib/python3/dist-packages")
import gpiod
from gpiod.line import Value


class TestVision(unittest.TestCase):
    def setUp(self):
        self.bridge = YoloBridge()
        self.addCleanup(self.bridge.close)
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), monitor.MaintenanceDashboard)
        self.http.yolo = self.bridge
        Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.host = "127.0.0.1:" + str(self.http.server_port)

    def fetch(self, path, method="GET", headers=None):
        conn = HTTPConnection(self.host, timeout=12)
        self.addCleanup(conn.close)
        conn.request(method, path, headers={"Origin": "http://" + self.host} if headers is None else headers)
        response = conn.getresponse()
        self.addCleanup(response.close)
        return response

    def test_nav(self):
        for i, url in enumerate(("/", "/history", "/recording", "/training", "/yolo")):
            html = self.fetch(url).read().decode()
            links = re.findall(r'<a class="topbar-link"([^>]*)>([^<]+)</a>', html)
            self.assertEqual([n for _, n in links], ["Live", "History", "Recording", "Training", "YOLO Live"])
            self.assertEqual([j for j, (a, _) in enumerate(links) if "aria-current" in a], [i])

    def test_scope(self):
        self.assertEqual(self.fetch("/api/yolo/local/streams/0", "POST", {}).status, 403)
        for mode in ("local", "wall"):
            for path in ("enable/0", "enable/2", "detect/0/" + "f" * 32):
                self.assertEqual(self.fetch(f"/api/yolo/{mode}/{path}", "POST").status, 403)
        self.assertEqual(self.fetch("/api/yolo/local/detect/0", "POST").status, 400)
        for bad in ("streams/1", "streams/0,2", "off/0/path", "../gpio27"):
            self.assertEqual(self.fetch("/api/yolo/local/" + bad, "POST").status, 404)
        self.assertIsNone(self.bridge.worker)

    def test_frame_bounds(self):
        for packet in [b"", struct.pack("!II", 2, 2)+b"\xff\xd8", struct.pack("!II", 0, 5000000),
                       struct.pack("!II", 0, 20)+b"\xff\xd8", struct.pack("!II", 0, 2)+b"no"]:
            dest = io.BytesIO()
            relay_frames(io.BytesIO(packet), dest, "0")
            self.assertEqual(dest.getvalue(), b"")

    def test_worker(self):
        # Prove the actual subprocess starts privately. Listing cameras does not stream.
        conn = self.bridge.connection("local", 5, start=True)
        with closing(conn):
            conn.request("GET", "/cameras")
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            self.assertTrue(set(json.load(r)).issubset({"0","2"}))

    def test_output_expiry(self):
        with patch.object(wall, "claim_output_line", return_value=(Mock(), Mock())) as claim, \
             patch.object(wall, "publish_ppe_warning") as publish, \
             patch.object(detection_relay, "ACTIVE_TIMEOUT", 0.1), closing(CameraOutputs()) as outputs:
            outputs.prepare(0)
            channel = outputs.channels[0]
            channel.enable("a")
            channel.enable("b")
            channel.update("a", True)
            channel.update("b", True)
            channel.disable("a")
            write = claim.return_value[1]
            write.assert_called_with(True)
            deadline = time.monotonic() + 2
            while channel.active() and time.monotonic() < deadline:
                time.sleep(0.02)
            write.assert_called_with(False)
            publish.assert_not_called()

    def test_sessions(self):
        # Exercise the real GPIO adapters with simulated connections and private files.
        tmp = Path(self.enterContext(TemporaryDirectory()))
        for module in (status_gpio, detection_relay):
            self.enterContext(patch.multiple(module, PPE_WARNING_FILE=tmp/"warning",
                                             RED_LED_STATUS_FILE=tmp/"led.json"))
        leds, relay = Mock(), Mock()
        relay.get_value.return_value = Value.INACTIVE
        def set_stop(pin, value):
            self.assertEqual(pin, 27)
            relay.get_value.return_value = value
        relay.set_value.side_effect = set_stop
        claim = self.enterContext(patch.object(gpiod, "request_lines", side_effect=[leds, relay]))
        gpio = self.enterContext(status_gpio.StatusGPIO("/dev/null"))
        def check_led(expected, motor_state="Alert"):
            gpio.update({"mode":"scored", "state":motor_state})
            self.assertEqual(wall.shared_red_led_status(), (17 in expected, motor_state == "Alert"))
            self.assertEqual(gpio.active_pins, expected)
            if leds.set_values.called:
                leds.set_values.assert_called_with({p:Value.ACTIVE if p in expected else Value.INACTIVE
                                                    for p in (14, 15, 17)})
        check_led({14}, "Normal")
        check_led({15}, "Warning")
        check_led(set())
        image = np.zeros((240, 320, 3), np.uint8)
        feeds = {i:wall.Feed(i) for i in (0, 2)}
        for i, feed in feeds.items():
            feed.jpeg = cv2.imencode(".jpg", image)[1].tobytes()
            feed.sequence = 1
            feed.next_prediction = time.monotonic() + 30
        with patch.multiple(wall, create=True, feeds=feeds, models={0:object(), 2:object()},
                            cameras=lambda:{0:"Test A",2:"Test B"}, detection_outputs={}), \
             Worker(self.bridge.path) as worker, \
             patch.object(self.bridge,"connection",side_effect=lambda mode, timeout, **kw: PrivateConnection(self.bridge.path,timeout)):
            Thread(target=worker.serve_forever,daemon=True).start()
            def post(path):
                response = self.fetch("/api/yolo/local/"+path, "POST",
                                      {"Origin":"http://"+self.host, "X-Camera-Output":"confirmed"})
                self.assertEqual(response.status,200)
                return response
            def assert_status(stop, violation):
                report = request_json(PrivateConnection(self.bridge.path, 1), "/gpio27")
                self.assertIs(report["stop_requested"], stop)
                self.assertEqual(report["level"], None if stop is None else "LOW" if stop else "HIGH")
                self.assertIs(report["ppe_violation"], violation)
            sessions = {}
            def detect(i, boxes):
                feeds[i].captured_at = time.monotonic()
                if i == 2:
                    wall.assess_ppe(boxes)
                feeds[i].cached_boxes = boxes
                self.assertEqual(json.load(post("detect/"+sessions[i])), boxes)
            try:
                video = {i:post("streams/"+str(i)) for i in feeds}
                for i, feed in feeds.items():
                    index, size = struct.unpack("!II", video[i].read(8))
                    self.assertEqual((index, video[i].read(size)), (i, feed.jpeg))
                self.assertEqual(claim.call_count, 1)
                assert_status(None, False)
                for i in (2, 0):
                    feeds[i].captured_at = time.monotonic()
                    sessions[i] = f"{i}/" + json.load(post(f"enable/{i}"))
                    if i == 2:
                        self.assertEqual(claim.call_count, 1)
                self.assertEqual(claim.call_count, 2)
                settings = claim.call_args.kwargs["config"][27]
                self.assertTrue(settings.active_low)
                self.assertEqual(settings.output_value, Value.INACTIVE)
                assert_status(False, False)
                person = {"label":"Person","box":[0.1,0.1,0.8,0.8]}
                hat = {"label":"Hardhat","box":[0.4,0.13,0.5,0.23]}
                missing = {"label":"NO-Mask","box":[0.4,0.22,0.5,0.33]}
                detect(0, [person.copy()])
                assert_status(True, False)
                check_led(set())
                detect(2, [person.copy()])
                assert_status(True, True)
                check_led({17})
                detect(0, [])
                assert_status(False, True)
                check_led({14, 17}, "Normal")
                detect(2, [person.copy(), hat])
                assert_status(False, False)
                check_led(set())
                detect(2, [person.copy(), hat, missing])
                assert_status(False, True)
                check_led({17})
                detect(2, [missing])
                assert_status(False, False)
                check_led(set())
                for i, feed in feeds.items():
                    detect(i, [person.copy()])
                    json.load(post("off/"+sessions[i]))
                    assert_status(False, False)
                    feed.error = "Test disconnect"
                    self.assertEqual(video[i].read(), b"")
                check_led(set())
            finally:
                for f in feeds.values():
                    f.error = "End test"
                worker.shutdown()
        relay.release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
