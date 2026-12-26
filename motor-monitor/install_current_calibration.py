"""Add automatic, voltage-based zero calibration to the Pi collector."""

import argparse
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile


MARKER = "MOTOR_MONITOR_ADC_ZERO_V1"

CURRENT_METHODS = '''    # MOTOR_MONITOR_ADC_ZERO_V1
    def current_calibration(self):
        with self.window_ready:
            reading = self.latest_reading()
            return {
                "sensor_voltage_v": reading["adc_input_v"] if reading else None,
                "zero_voltage_v": self.zero_a0 if self.mode == "dc" else None,
                "calibrated_at_utc": self.calibrated_at_utc,
                "available": self.mode == "dc" and reading is not None,
                "estimated_sensor_out_v": reading["estimated_sensor_out_v"] if reading else None,
                "estimated_zero_out_v": self.zero_voltage if self.mode == "dc" else None,
            }

    def calibrate_zero(self):
        if self.mode != "dc":
            raise ValueError("Set zero current is available in DC mode.")
        if self.latest_reading() is None:
            raise TimeoutError("No current sensor reading. Check the ADS1115 and try again.")
        last_started_at = time.monotonic()
        deadline = last_started_at + 5.0
        voltages = []
        with self.window_ready:
            while len(voltages) < 5:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self.window_ready.wait_for(
                    lambda: self.window is not None and self.window[0] > last_started_at,
                    timeout=remaining,
                ):
                    raise TimeoutError("Not enough fresh current readings. Check the ADS1115 and try again.")
                last_started_at, adc_input_v, nominal_rms_a = self.window
                if self.latest_reading() is None or not math.isfinite(adc_input_v):
                    raise TimeoutError("The current sensor stopped reporting. Try again when readings return.")
                amps = (adc_input_v - self.zero_a0) * self.divider_ratio / self.sensitivity
                if amps >= 0.10:
                    raise ValueError("Current rose above the running threshold. Switch off the motor and try again.")
                voltages.append(adc_input_v)
            spread_a = (max(voltages) - min(voltages)) * self.divider_ratio / self.sensitivity
            if spread_a > 0.10:
                raise ValueError("Current sensor voltage moved during calibration. Keep the motor off and try again.")
            zero_adc = median(voltages)
            zero_out = zero_adc * self.divider_ratio
            self.calibration_ratio(zero_out, zero_adc)
            self.save_calibration(zero_out, zero_adc, self.divider_ratio)
            self.publish_current(adc_input_v, nominal_rms_a)
        return self.current_calibration()

    def calibrate(self, zero_voltage):
'''

MANUAL_SAVE = '''            values = {"zero_out_v": zero_voltage, "zero_a0_v": a0}
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.calibration_file.parent, delete=False,
            ) as destination:
                pending = Path(destination.name)
                try:
                    json.dump(values, destination)
                    destination.close()
                    pending.replace(self.calibration_file)
                finally:
                    pending.unlink(missing_ok=True)
            self.zero_voltage = zero_voltage
            self.zero_a0 = a0
            self.divider_ratio = ratio
            with self.lock:
                self.segment += 1
            self.publish_current(a0, nominal_rms_a)
            return {**values, "divider_ratio": ratio}
'''

SHARED_SAVE = '''            values = self.save_calibration(zero_voltage, a0, ratio)
            self.publish_current(a0, nominal_rms_a)
            return {**values, "divider_ratio": ratio}

    def save_calibration(self, zero_voltage, adc_input_v, divider_ratio):
        # The caller holds window_ready while updating this voltage reference.
        calibrated_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        values = {
            "zero_out_v": zero_voltage, "zero_a0_v": adc_input_v,
            "calibrated_at_utc": calibrated_at,
        }
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.calibration_file.parent, delete=False,
        ) as destination:
            pending = Path(destination.name)
            try:
                json.dump(values, destination)
                destination.close()
                pending.replace(self.calibration_file)
            finally:
                pending.unlink(missing_ok=True)
        self.zero_voltage = zero_voltage
        self.zero_a0 = adc_input_v
        self.divider_ratio = divider_ratio
        self.calibrated_at_utc = calibrated_at
        with self.lock:
            self.segment += 1
        return values
'''

POST_CALIBRATION = '''    def calibrate_current_zero(self):
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            self.send_json(404, {"error": "Unknown action."})
            return
        length = self.headers.get("Content-Length", "")
        if (self.headers.get_content_type() != "application/json"
                or self.headers.get("Transfer-Encoding")
                or not re.fullmatch(r"[0-9]{1,2}", length) or not 0 < int(length) <= 32):
            self.send_json(400, {"error": "Expected an empty JSON object."})
            return
        try:
            data = json.loads(self.rfile.read(int(length)))
        except (ValueError, TypeError):
            data = None
        if data != {}:
            self.send_json(400, {"error": "Expected an empty JSON object."})
            return
        if not self.server.current_calibration_lock.acquire(blocking=False):
            self.send_json(409, {"error": "Another calibration or recording action is in progress."})
            return
        try:
            recorder = self.server.recorder
            with recorder.lock:
                recording = recorder.active is not None
            if recording:
                self.send_json(409, {"error": "Stop the active dataset recording before calibrating current."})
                return
            calibration = self.server.sensors["/api/current"].calibrate_zero()
        except ValueError as error:
            self.send_json(409, {"error": str(error)})
        except TimeoutError as error:
            self.send_json(503, {"error": str(error)})
        except OSError:
            logging.exception("Could not save current calibration")
            self.send_json(500, {"error": "The dashboard could not save the calibration."})
        else:
            self.send_json(200, calibration)
        finally:
            self.server.current_calibration_lock.release()

    def calibrate_current(self):
'''


def patch_source(source):
    if MARKER in source:
        if CURRENT_METHODS not in source or POST_CALIBRATION not in source or SHARED_SAVE not in source:
            raise ValueError("The installed calibration differs from the expected source.")
        return source
    changes = (
        ("from collections import deque\n", "from collections import deque\nfrom datetime import datetime, timezone\n"),
        ("from pathlib import Path\n", "from pathlib import Path\nfrom statistics import median\n"),
        ("        self.zero_a0 = zero_voltage / self.divider_ratio\n",
         "        self.zero_a0 = zero_voltage / self.divider_ratio\n        self.calibrated_at_utc = None\n"),
        ("            self.zero_a0 = a0\n        except FileNotFoundError:\n",
         "            self.zero_a0 = a0\n            self.calibrated_at_utc = values.get(\"calibrated_at_utc\")\n"
         "        except FileNotFoundError:\n"),
        ("    def calibrate(self, zero_voltage):\n", CURRENT_METHODS),
        ("self.window[0] >= requested_at,", "self.window[0] > requested_at,"),
        (MANUAL_SAVE, SHARED_SAVE),
        ('        if path == "/api/current/calibrate":\n',
         '        if path == "/api/current/zero":\n            self.calibrate_current_zero()\n            return\n'
         '        if path == "/api/current/calibrate":\n'),
        ('            actions[path]()\n', '            with self.server.current_calibration_lock:\n'
         '                actions[path]()\n'),
        ("    def calibrate_current(self):\n", POST_CALIBRATION),
        ('            calibration = self.server.sensors["/api/current"].calibrate(zero_voltage)\n',
         '            with self.server.current_calibration_lock:\n'
         '                calibration = self.server.sensors["/api/current"].calibrate(zero_voltage)\n'),
        ("        if path in self.server.sensors:\n",
         '        if path == "/api/current/zero":\n'
         '            if self.client_address[0] not in ("127.0.0.1", "::1"):\n'
         '                self.send_json(404, {"error": "Unknown action."}, include_body)\n'
         '            else:\n'
         '                calibration = self.server.sensors["/api/current"].current_calibration()\n'
         '                self.send_json(200, calibration, include_body)\n'
         "        elif path in self.server.sensors:\n"),
        ("        server.recorder = recorder\n", "        server.recorder = recorder\n"
         "        server.current_calibration_lock = Lock()\n"),
    )
    for before, after in changes:
        if source.count(before) != 1:
            raise ValueError("Collector source changed near " + before.splitlines()[0].strip())
        source = source.replace(before, after, 1)
    return source


def install(collector, *, check=False):
    target = collector / "dashboard.py"
    original = target.read_bytes()
    source = original.decode("utf-8")
    updated = patch_source(source)
    compile(updated, str(target), "exec")
    if updated == source:
        print("Collector current calibration already installed.")
        return
    if check:
        print("Collector current calibration patch checked.")
        return
    backup = collector / "dashboard.py.before-current-calibration"
    if backup.exists():
        if backup.read_bytes() != original:
            raise ValueError("The current calibration backup differs from the collector source.")
    else:
        with backup.open("xb") as handle:
            handle.write(original)
    with NamedTemporaryFile(dir=collector, prefix=".dashboard-calibration-", delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(updated.encode("utf-8"))
            handle.close()
            pending.chmod(stat.S_IMODE(target.stat().st_mode))
            os.replace(pending, target)
        finally:
            pending.unlink(missing_ok=True)
    print("Collector current calibration installed. Restart the collector when dataset recording is idle.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collector", type=Path)
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    install(arguments.collector, check=arguments.check)
