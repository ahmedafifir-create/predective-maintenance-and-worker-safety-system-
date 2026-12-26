"""Build causal five-second sensor features for the trained motor model."""

from collections import deque
from datetime import timedelta, timezone
from math import isfinite

import numpy as np


TEMPERATURE = "temperature_c"
SOUND = "sound_relative_db"
CURRENT = "current_a_dc"
AXES = ("acceleration_x_m_s2", "acceleration_y_m_s2", "acceleration_z_m_s2")
MAGNITUDE = "acceleration_magnitude_m_s2"
SENSORS = (TEMPERATURE, SOUND, CURRENT, *AXES, MAGNITUDE)
FEATURE_COLUMNS = (
    "temperature_rate_c_per_min",
    "sound_median_db",
    "current_median_a",
    "vibration_dynamic_rms",
    "vibration_dynamic_p95",
)

WINDOW_SECONDS = 5
WINDOW = timedelta(seconds=WINDOW_SECONDS)
THERMAL_HISTORY_WINDOWS = 30 // WINDOW_SECONDS
MAX_GAP = timedelta(seconds=1)
MIN_SPAN = timedelta(seconds=4.5)
MIN_SAMPLES = 100
MIN_VALID_FRACTION = 0.95
SUSPECT_MAGNITUDE = 100.0
TEMPERATURE_RESTART_VALUE = 85.0
TEMPERATURE_RESTART_JUMP = 10.0
NAN = float("nan")


class FeatureStream:
    """Accumulate an open feature window and emit it when the next one begins."""

    def __init__(self):
        self._anchor = None
        self._bucket = 0
        self._previous_time = None
        self._previous_temperature = NAN
        self._first_time = None
        self._rows = []
        self._missing = self._invalid = self._suspect_temp = self._gap = False
        self._thermal_history = deque(maxlen=THERMAL_HISTORY_WINDOWS + 1)

    def push(self, timestamp, readings):
        """Accept one sample and return a completed window, if any.

        Duplicate or delayed timestamps are ignored. Use a fresh stream on each
        recording restart so windows and thermal history stay within one run.
        """
        if timestamp.utcoffset() is None:
            raise ValueError("Live sensor timestamps must specify a timezone.")
        timestamp = timestamp.astimezone(timezone.utc)
        previous_time = self._previous_time
        if previous_time is not None and timestamp <= previous_time:
            return None

        if self._anchor is None:
            self._anchor = timestamp
        bucket = (timestamp - self._anchor) // WINDOW
        completed = None
        if self._rows and bucket != self._bucket:
            completed = self._finish_window()
            self._rows.clear()
            self._missing = self._invalid = self._suspect_temp = self._gap = False
        if not self._rows:
            self._bucket = bucket
            self._first_time = timestamp

        self._gap |= previous_time is not None and timestamp - previous_time > MAX_GAP
        self._previous_time = timestamp
        self._rows.append(self._read_values(readings))
        return completed

    def _read_values(self, readings):
        values = []
        for sensor in SENSORS:
            value = readings.get(sensor)
            if value is None or isinstance(value, str) and not value.strip():
                self._missing = True
                values.append(NAN)
                continue
            try:
                numeric = float(value)
            except (ValueError, TypeError, OverflowError):
                numeric = NAN
            if not isfinite(numeric):
                self._invalid = True
                numeric = NAN
            values.append(numeric)

        temperature = values[0]
        if temperature == TEMPERATURE_RESTART_VALUE:
            previous = self._previous_temperature
            if not isfinite(previous) or abs(temperature - previous) >= TEMPERATURE_RESTART_JUMP:
                self._suspect_temp = True
                values[0] = NAN
        elif isfinite(temperature):
            self._previous_temperature = temperature
        return values

    def _finish_window(self):
        values = np.asarray(self._rows, dtype=float)
        count = len(values)
        channels = values[:, :3]
        observed = [column[np.isfinite(column)] for column in channels.T]
        temperature, sound, current = (float(np.median(column)) if len(column) else NAN for column in observed)
        axes = values[:, 3:6]
        axis_norm = np.hypot(np.hypot(axes[:, 0], axes[:, 1]), axes[:, 2])
        peaks = np.fmax(axis_norm, values[:, 6])
        usable_peaks = peaks[~np.isnan(peaks)]
        peak = float(usable_peaks.max()) if len(usable_peaks) else NAN
        axis_values = axes[np.isfinite(axes).all(axis=1)]
        vibration_rms = vibration_p95 = NAN
        if len(axis_values):
            centered = axis_values - np.median(axis_values, axis=0)
            norms = np.hypot(np.hypot(centered[:, 0], centered[:, 1]), centered[:, 2])
            vibration_p95 = float(np.quantile(norms, 0.95))
            if isfinite(vibration_p95):
                vibration_rms = 0.0
                if vibration_p95 > 0.0:
                    normalized = np.minimum(norms, vibration_p95) / vibration_p95
                    vibration_rms = vibration_p95 * float(np.sqrt(np.mean(normalized ** 2)))

        sufficient_coverage = count >= MIN_SAMPLES and self._previous_time - self._first_time >= MIN_SPAN
        sufficient_sensors = min(len(axis_values), *map(len, observed)) >= count * MIN_VALID_FRACTION
        sufficient_sensors = sufficient_sensors and isfinite(vibration_rms)
        base_eligible = sufficient_coverage and sufficient_sensors and not self._gap
        self._thermal_history.append((self._bucket, base_eligible, temperature))
        first_bucket, _, first_temperature = self._thermal_history[0]
        has_history = (
            len(self._thermal_history) == self._thermal_history.maxlen
            and self._bucket - first_bucket == THERMAL_HISTORY_WINDOWS
            and all(eligible for _, eligible, _ in self._thermal_history)
        )
        rate = (temperature - first_temperature) * 2.0 if has_history else NAN
        flags = (
            (self._missing, "missing_sensor"),
            (self._invalid, "invalid_sensor"),
            (peak > SUSPECT_MAGNITUDE, "suspect_acceleration"),
            (self._suspect_temp, "suspect_temperature"),
            (self._gap, "timestamp_gap"),
            (not sufficient_coverage, "insufficient_coverage"),
            (not sufficient_sensors, "insufficient_sensor_data"),
            (base_eligible and not has_history, "temperature_history"),
        )
        return {
            "timestamp_utc": self._anchor + (self._bucket + 1) * WINDOW,
            "eligible": base_eligible and has_history and isfinite(rate),
            "quality_flags": ";".join(label for flagged, label in flags if flagged),
            TEMPERATURE: temperature if isfinite(temperature) else None,
            "samples": count,
            "temperature_rate_c_per_min": rate if isfinite(rate) else None,
            "sound_median_db": sound if isfinite(sound) else None,
            "current_median_a": current if isfinite(current) else None,
            "vibration_dynamic_rms": vibration_rms if isfinite(vibration_rms) else None,
            "vibration_dynamic_p95": vibration_p95 if isfinite(vibration_p95) else None,
            "vibration_peak_m_s2": peak if isfinite(peak) else None,
        }
