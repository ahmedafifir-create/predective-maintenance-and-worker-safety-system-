"""Offline integration checks. Use python -B -m unittest test_lab from this directory."""
import csv
from io import BytesIO
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
import numpy as np

import lab
import trainer
from history_store import HistoryStore, HistoryCloudError
from unittest.mock import Mock
from features import SENSORS
from inference import load_model
from monitor import LiveMonitor, MaintenanceDashboard, STEP
from test_live import window
sys.path.insert(0, str(lab.HERE.parent / "ds18b20-dashboard"))
from datasets import DatasetRecorder, select_frames


class TestLab(unittest.TestCase):
    def setUp(self):
        # Use the recorder's disk. The Pi mounts a small, memory-backed /tmp.
        tmp = tempfile.TemporaryDirectory(dir=lab.HERE)
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.recorder = DatasetRecorder(self.path, SENSORS)
        self.library = lab.Lab(lab.HERE / "model.npz")
        self.addCleanup(self.library.cancel)
        def collector(action=None):
            if action:
                getattr(self.recorder, action)()
            return self.recorder.snapshot()
        self.env = patch.multiple(lab, LIBRARY=self.path / "models", DATASETS=self.path, collector=collector)
        self.env.start()
        self.addCleanup(self.env.stop)

    def fixture(self, current=0.4):
        path = self.path / "dataset-20261201T130000Z-abc12345.csv"
        ts = datetime.now(timezone.utc)
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp_utc", *SENSORS])
            for i in range(180 * 40):
                writer.writerow([(ts + timedelta(milliseconds=i*25)).isoformat(), 25+i//800/10,
                                 85+i%2, current, i%5, -1, 9, 10])
        return path

    def test_gradient(self):
        with np.load(self.library.live) as a:
            params = {k: a[k].astype(float) for k in trainer.KEYS}
        x = np.random.default_rng(1).normal(size=(2, 12, 5))
        loss, g = trainer.loss_and_grad(x, params)
        for k in trainer.KEYS:
            index = np.unravel_index(np.abs(g[k]).argmax(), params[k].shape)
            v = params[k][index]
            params[k][index] = v + 1e-5
            high = trainer.loss_and_grad(x, params)[0]
            params[k][index] = v - 1e-5
            low = trainer.loss_and_grad(x, params)[0]
            params[k][index] = v
            self.assertAlmostEqual(g[k][index], (high-low)/2e-5, places=7, msg=k)

    def test_record(self):
        r = self.recorder
        r.start()
        for i in range(800):
            r.append(0, (None, 80, .5, 1, 2, 3, 4), time.monotonic())
        r.note_full_fifo()
        self.assertEqual(lab.recordings()["files"], [])
        r.stop()
        saved = lab.recordings()["files"][0]
        self.assertEqual(saved["stats"]["rows"], 800)
        self.assertEqual(saved["stats"]["missing"], 800)
        self.assertEqual(saved["stats"]["full_fifo"], 1)
        with r.open_dataset(saved["id"]) as src:
            self.assertEqual(len(src.readlines()), 801)

    def test_clock(self):
        samples = []
        for i in range(200):
            samples.extend(select_frames(range(i*7, (i+1)*7), 0, i/200, (i+1)/200))
        self.assertEqual(len(samples), 800)
        self.assertEqual(len({idx for _, idx in samples}), 800)
        np.testing.assert_allclose(np.diff([t for t, _ in samples]), 0.00125)
        self.assertEqual(len(list(select_frames([1, 2], 0, 0, 0.1))), 2)
        self.assertFalse(list(select_frames([], 0, 0, 1)))

    def test_reject(self):
        request = dict(parent=None, name="Test", epochs=2, files=["../outside.csv"])
        with self.assertRaises(ValueError):
            self.library.start(request)
        request.update(files=[self.fixture(0).name], parent="../../bad.npz")
        with self.assertRaises(ValueError):
            self.library.start(request)
        self.assertFalse(list(trainer.sequences(self.fixture(0), 12, lambda f: None)))

    def test_train_and_resume(self):
        request = dict(parent=None, name="Test", epochs=2, files=[self.fixture().name])
        original = self.library.live.read_bytes()
        for parent in [None, "previous", "live.npz"]:
            if parent == "previous":
                parent = output.name
            self.library.start({**request, "parent": parent})
            for _ in range(300):
                if self.library.process is None:
                    break
                time.sleep(.05)
            job = self.library.status()["job"]
            self.assertEqual(job["state"], "complete", job)
            output = lab.LIBRARY / job["output"]
            load_model(output)
            if parent:
                with np.load(output) as a, np.load(self.library.models()[parent]) as b:
                    np.testing.assert_equal(a["centers"], b["centers"])
                    self.assertGreater(int(a["steps"]), int(b.get("steps", 0)))
                    for key in trainer.KEYS:
                        self.assertFalse(np.array_equal(a[key], b[key]), key)
        self.assertEqual(self.library.live.read_bytes(), original)
        self.assertEqual(len(self.library.models()), 4)

    def test_cancel(self):
        request = dict(parent=None, name="Cancel", epochs=200, files=[self.fixture().name])
        self.library.start(request)
        with self.assertRaises(lab.Conflict):
            self.library.start(request)
        self.library.cancel()
        for _ in range(100):
            if self.library.process is None:
                break
            time.sleep(.05)
        self.assertEqual(self.library.status()["job"]["state"], "cancelled")
        self.assertEqual(len(self.library.models()), 1)

    def test_activate_and_restore(self):
        lab.LIBRARY.mkdir()
        output = lab.LIBRARY / "run-123456789abc.npz"
        with np.load(self.library.live) as original:
            archive = dict(original)
        archive.update(warning_threshold=0.7, alert_threshold=1.1, sequence_windows=3,
                       training_metadata=json.dumps({"name": "Pump A"}))
        np.savez(output, **archive)
        monitor = LiveMonitor(load_model(self.library.live), capture=Mock())
        now = datetime.now(timezone.utc)
        for i in range(20):
            monitor.finish_window(window(now - STEP * (20 - i)))
        self.assertTrue(monitor.score_history)
        previous = monitor.rows[-1]["timestamp_utc"]
        # Exercise the dashboard POST handler without opening a network socket.
        payload = json.dumps({"id": output.name}).encode()
        request = (b"POST /api/training/activate HTTP/1.0\r\nHost: localhost:8766\r\n"
                   b"Origin: http://localhost:8766\r\nContent-Type: application/json\r\n"
                   b"Content-Length: %d\r\n\r\n" % len(payload)) + payload
        connection = Mock()
        connection.makefile.return_value = BytesIO(request)
        connection.getsockname.return_value = ("127.0.0.1", 8766)
        MaintenanceDashboard(connection, ("127.0.0.1", 1111), Mock(lab=self.library, monitor=monitor))
        self.assertIn(b"200 OK", connection.sendall.call_args_list[0].args[0])
        self.assertEqual(self.library.status()["active_id"], output.name)
        snapshot = monitor.snapshot(after=previous)
        self.assertEqual(snapshot["active_model"], {"id": output.name, "label": "Pump A · 123456"})
        self.assertEqual(snapshot["thresholds"], {"warning": 0.7, "alert": 1.1})
        self.assertFalse(snapshot["incremental"])
        self.assertFalse(snapshot["rows"])
        self.assertFalse(monitor.score_history)
        self.assertFalse(monitor.feature_history)
        self.assertEqual(monitor.state.state, "Normal")
        for i in range(3):
            monitor.finish_window(window(now + STEP * i))
        self.assertEqual([r["mode"] for r in monitor.rows], ["warming_up", "warming_up", "scored"])
        expected, _ = load_model(output).score(list(monitor.feature_history))
        self.assertAlmostEqual(monitor.rows[-1]["score"], expected)
        archived = monitor.capture.complete_window.call_args.args[2]
        self.assertEqual(archived["model"], snapshot["active_model"])
        self.assertEqual(archived["thresholds"], snapshot["thresholds"])
        self.library.activate(output.name, monitor)
        self.assertEqual(len(monitor.rows), 3)
        restarted = lab.Lab(self.library.live)
        other = LiveMonitor(load_model(restarted.live))
        restarted.restore(other)
        self.assertEqual(other.active_model, monitor.active_model)
        self.assertEqual(other.model.sequence_windows, 3)
        with self.assertRaises(lab.Conflict):
            restarted.delete_file(output.name, False)
        restarted.activate("live.npz", other)
        self.assertEqual(other.thresholds, other.default_thresholds)
        restarted.delete_file(output.name, False)
        self.assertFalse(output.exists())

    def test_invalid_selection_preserves_live_model(self):
        lab.LIBRARY.mkdir()
        output = lab.LIBRARY / "run-abcdef123456.npz"
        monitor = LiveMonitor(load_model(self.library.live))
        original = monitor.model
        output.write_bytes(b"broken")
        for name in (None, [], "../model.npz", "run-000000000000.npz", output.name):
            with self.assertRaises(ValueError):
                self.library.activate(name, monitor)
        self.assertTrue(self.library.status()["models"][1]["issue"])
        with np.load(self.library.live) as saved:
            np.savez(output, **{**saved, "window_seconds": 99})
        with self.assertRaises(ValueError):
            self.library.activate(output.name, monitor)
        output.write_bytes(self.library.live.read_bytes())
        with patch.object(Path, "replace", side_effect=OSError("no space")), self.assertRaises(lab.Conflict):
            self.library.activate(output.name, monitor)
        self.assertIs(monitor.model, original)
        self.assertFalse((lab.LIBRARY / "active.json").exists())
        self.library.activate(output.name, monitor)
        output.unlink()
        restarted = lab.Lab(self.library.live)
        other = LiveMonitor(load_model(restarted.live))
        with self.assertLogs(level="WARNING"):
            restarted.restore(other)
        self.assertEqual(other.active_model["id"], "live.npz")
        self.assertTrue(restarted.status()["selection_error"])

    def test_delete(self):
        key = self.path / "key"
        key.write_text("temporary-test-only")
        with patch.object(lab, "DELETE_KEY", key):
            with self.assertRaises(PermissionError):
                lab.authorize({"code": "invalid-code-example"})
            lab.authorize({"code": key.read_text()})
        path = self.fixture()
        self.recorder.start()
        with self.assertRaises(lab.Conflict):
            self.library.delete_file(self.recorder.active, True)
        self.recorder.stop()
        for name in ("live.npz", "signed-v1.npz", "../model.npz"):
            with self.assertRaises(lab.Conflict):
                self.library.delete_file(name, False)
        self.library.delete_file(path.name, True)
        self.assertFalse(path.exists())
        lab.LIBRARY.mkdir()
        output = lab.LIBRARY / "run-123456789abc.npz"
        output.touch()
        self.library.delete_file(output.name, False)
        self.assertFalse(output.exists())

    def test_cloud(self):
        cloud = Mock()
        store = HistoryStore(self.path / "history.db", cloud)
        data = dict(start="2026-01-01T00:00:00Z", end="2026-01-01T01:00:00Z")
        with self.assertRaises(ValueError):
            store.cloud_removal(data, True)
        cloud.rpc.assert_not_called()
        cloud.rpc.return_value = dict(batches=4, scores=4, revision="a"*32, deleted=False)
        info = store.cloud_removal(data)
        self.assertIsNone(cloud.rpc.call_args.kwargs["p_revision"])
        data.update(revision=info["revision"])
        cloud.rpc.return_value["deleted"] = True
        self.assertTrue(store.cloud_removal(data, True)["deleted"])
        cloud.rpc.side_effect = HistoryCloudError("offline")
        with self.assertRaises(HistoryCloudError):
            store.cloud_removal(data)
        store.save_batch("pending", data["start"], data["end"], b"", 0, [{"timestamp_utc": data["start"]}])
        with self.assertRaisesRegex(HistoryCloudError, "upload"):
            store.cloud_removal(data, True)
        self.assertEqual(store.pending_count(), 1)

