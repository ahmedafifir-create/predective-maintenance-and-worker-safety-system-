"""Live chart tests using synthetic five-second windows, without hardware."""
from datetime import datetime, timedelta, timezone
import gzip
import json
import unittest
from unittest.mock import Mock

from features import FEATURE_COLUMNS
from forecast import LIVE_SECONDS, WINDOW_SECONDS, forecast_thresholds
from monitor import LIVE_WINDOWS, LiveMonitor, STEP, live_json


class Model:
    feature_names = FEATURE_COLUMNS
    sequence_windows = 1
    window_seconds = WINDOW_SECONDS
    warning_threshold = 1.5
    alert_threshold = 2.5

    def score(self, history):
        return history[-1][0], "Test score"


def window(stamp, score=1.0, current=1.0, gap=False):
    return {**dict.fromkeys(FEATURE_COLUMNS, score), "timestamp_utc": stamp,
            "quality_flags": "timestamp_gap" if gap else "", "current_median_a": current,
            "eligible": not gap}


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.live = LiveMonitor(Model())

    def test_full_run_and_archive(self):
        archive = Mock()
        for i in range(720):
            if i == 719:
                self.live.capture = archive
            self.live.finish_window(window(self.now - (719 - i) * STEP, 0.5 + i / 1440))
        last = self.live.rows[-1]
        self.assertEqual(last["run_seconds"], 3600)
        self.assertEqual(self.live.snapshot()["forecast_settings"]["horizon_seconds"], 3600)
        self.assertEqual(len(self.live.rows), 720)
        self.assertEqual(last["forecasts"]["warning"]["status"], "beyond_horizon")
        self.assertAlmostEqual(last["forecasts"]["warning"]["crossing_offset_seconds"], 3605)
        saved = archive.complete_window.call_args.args[2]
        self.assertNotIn("run_seconds", saved)
        self.assertEqual(saved["forecasts"]["warning"]["status"], "no_rising_trend")
        self.live.finish_window(window(self.now + STEP, current=0))
        self.assertEqual(self.live.rows[-1]["run_seconds"], 0)
        self.assertEqual(self.live.rows[-1]["forecasts"]["warning"]["status"], "insufficient_history")
        self.live.finish_window(window(self.now + 2 * STEP))
        self.assertEqual(self.live.rows[-1]["run_seconds"], 5)
        self.live.finish_window(window(self.now + 6 * STEP))
        self.assertEqual(self.live.rows[-1]["run_seconds"], 5)
        self.live.finish_window(window(self.now + 7 * STEP, gap=True))
        self.assertEqual(self.live.rows[-1]["run_seconds"], 5)

    def test_long_threshold_crossings(self):
        for hours in (1, 12, 24):
            with self.subTest(hours=hours):
                seconds = hours * 3600
                n = seconds // WINDOW_SECONDS
                scores = [0.5 + (i + 1) * 0.5 / n for i in range(n)]
                forecasts = forecast_thresholds(scores, self.now, {"warning": 1.5, "alert": 2.5})
                self.assertEqual(forecasts["warning"]["eta_seconds"], seconds)
                self.assertEqual(forecasts["warning"]["crossing_utc"],
                                 (self.now + timedelta(hours=hours)).isoformat())
                self.assertEqual(forecasts["alert"]["status"], "beyond_horizon")
                clipped = forecast_thresholds(scores, self.now, {"warning": 1.5},
                                              horizon_seconds=seconds // 2)
                self.assertEqual(clipped["warning"]["status"], "beyond_horizon")
        for values, expected in (([0.2] * 500, "no_rising_trend"), ([1.7] * 500, "reached"),
                                 ([0.5] * 100 + [None] + [1.0] * 11, "insufficient_history")):
            self.assertEqual(forecast_thresholds(values, self.now, {"warning": 1.5})["warning"]["status"], expected)

    def test_day_limit(self):
        self.live.idle = False
        self.live.last_window = self.now - STEP
        self.live.run_seconds = LIVE_SECONDS
        self.live.score_history.extend([0.4] * LIVE_WINDOWS)
        self.live.finish_window(window(self.now, 0.4))
        self.assertEqual(self.live.rows[-1]["run_seconds"], 86400)
        self.assertEqual(self.live.rows[-1]["lookback_seconds"], 86400)
        self.assertEqual(len(self.live.score_history), LIVE_WINDOWS)

    def test_stale_or_interrupted_run(self):
        self.live.idle = False
        self.live.last_window = self.now - STEP
        self.live.run_seconds = 3600
        self.live.score_history.extend([0.7] * 720)
        self.live.finish_window(window(self.now, 0.7))
        self.live.reading = dict(timestamp_utc=self.now.isoformat(), current_a_dc=1.0, required_missing=False)
        self.assertEqual(self.live.snapshot()["forecasts"]["warning"]["status"], "no_rising_trend")
        self.live.reading["timestamp_utc"] = (self.now - STEP).isoformat()
        self.assertEqual(self.live.snapshot()["forecasts"]["warning"]["status"], "insufficient_history")
        self.live.finish_window(window(self.now + STEP, gap=True))
        self.assertFalse(self.live.score_history)
        self.assertEqual(self.live.rows[-1]["run_seconds"], 5)
        self.live.reset_signal_history()
        self.assertEqual(self.live.run_seconds, 0)

    def test_incremental_day(self):
        start = self.now - timedelta(days=1)
        for i in range(LIVE_WINDOWS + 1):
            self.live.finish_window(window(start + i * STEP, current=0.0))
        first = self.live.rows[0]["timestamp_utc"]
        previous = self.live.rows[-2]["timestamp_utc"]
        response = self.live.snapshot(after=previous)
        self.assertEqual(response["first_utc"], (start + STEP).isoformat())
        self.assertTrue(response["incremental"])
        self.assertEqual(len(response["rows"]), 1)
        self.assertEqual(self.live.snapshot(after=self.now.isoformat())["rows"], [])
        complete = self.live.snapshot(after=first)
        self.assertFalse(complete["incremental"])
        self.assertEqual(len(complete["rows"]), LIVE_WINDOWS)
        self.assertEqual(self.live.snapshot(include_history=False)["rows"], [])
        self.assertEqual(json.loads(gzip.decompress(live_json(complete, True))), complete)
        self.assertEqual(json.loads(live_json(response, False)), response)


if __name__ == "__main__":
    unittest.main()
