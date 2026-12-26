"""Use the Pi collector's measured DC current calibration over loopback."""

import json
from math import isfinite
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


COLLECTOR_ZERO_URL = "http://127.0.0.1:8765/api/current/zero"
STATUS_TIMEOUT_S = 3
EMPTY_STATUS = {"sensor_voltage_v": None, "zero_voltage_v": None, "calibrated_at_utc": None,
                "available": False}


class CalibrationError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class CurrentCalibration:
    def __init__(self, url=COLLECTOR_ZERO_URL):
        self.url = url
        self.lock = Lock()
        self.last_update = None
        self.status = EMPTY_STATUS.copy()

    def snapshot(self):
        with self.lock:
            status = self.status.copy()
            if self.last_update is None or monotonic() - self.last_update >= STATUS_TIMEOUT_S:
                status.update(sensor_voltage_v=None, available=False)
            return status

    def poll(self, stop):
        while not stop.is_set():
            try:
                self.read()
            except CalibrationError:
                pass
            stop.wait(1)

    def read(self, *, apply=False):
        started = monotonic()
        request = Request(self.url, headers={"Accept": "application/json"})
        if apply:
            request.data = b"{}"
            request.add_header("Content-Type", "application/json")
        try:
            with urlopen(request, timeout=8 if apply else 0.75) as response:
                result = json.loads(response.read(8192))
            status = {key: result[key] for key in EMPTY_STATUS}
            for name in ("sensor_voltage_v", "zero_voltage_v"):
                value = status[name]
                if value is not None and (type(value) not in (int, float) or not isfinite(value) or abs(value) > 0.320):
                    raise ValueError("Collector returned an invalid voltage")
            status["available"] = status["available"] is True and status["sensor_voltage_v"] is not None
        except HTTPError as error:
            with error:
                if error.code in (400, 409, 422, 503):
                    try:
                        message = json.loads(error.read(8192))["error"]
                        if isinstance(message, str):
                            raise CalibrationError(error.code, message) from None
                    except (ValueError, KeyError, TypeError):
                        pass
            raise CalibrationError(503, "The current sensor could not calibrate right now.") from None
        except (URLError, OSError, ValueError, KeyError, TypeError, OverflowError):
            raise CalibrationError(503, "The current sensor calibration is temporarily unavailable.") from None
        with self.lock:
            if apply or self.last_update is None or started >= self.last_update:
                self.status = status
                self.last_update = monotonic()
        return status.copy()
