"""Drive the motor indicators and the independent, PPE-only red LED."""

import json
import logging
import os
import time
from pathlib import Path

STATUS_PINS = {"Normal": 14, "Warning": 15}
PPE_LED_PIN = 17
OUTPUT_PINS = (*STATUS_PINS.values(), PPE_LED_PIN)
STATUS_DIR = Path.home() / ".local/share/motor-monitor"
PPE_WARNING_FILE = STATUS_DIR / "ppe-warning-until"
# Keep the periodic status report on the user runtime filesystem.
RED_LED_STATUS_FILE = Path(f"/run/user/{os.getuid()}/motor-monitor-red-led.json")
RED_LED_REPORT_INTERVAL = 2
RED_LED_REPORT_TTL = 6


def ppe_warning_active():
    try:
        deadline = float(PPE_WARNING_FILE.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return False
    return 0 < deadline - time.time() <= 4


class StatusGPIO:
    def __init__(self, chip_path):
        import gpiod
        from gpiod.line import Bias, Direction, Value

        self.active = Value.ACTIVE
        self.inactive = Value.INACTIVE
        self.active_pins = set()
        self.last_report = None
        self.next_report = 0
        self.request = gpiod.request_lines(
            chip_path,
            consumer="motor-maintenance",
            config={OUTPUT_PINS: gpiod.LineSettings(
                direction=Direction.OUTPUT, bias=Bias.PULL_DOWN, output_value=Value.INACTIVE,
            )},
        )

    def update(self, motor):
        state = motor["state"] if motor["mode"] == "scored" else None
        selected = STATUS_PINS.get(state)
        active_pins = {selected} if selected is not None else set()
        if ppe_warning_active():
            active_pins.add(PPE_LED_PIN)
        if active_pins != self.active_pins:
            self.write(active_pins)
            self.active_pins = active_pins
        self.report_red_led(motor_alert=state == "Alert")

    def report_red_led(self, *, motor_alert):
        red_led_on = PPE_LED_PIN in self.active_pins
        state = (red_led_on, motor_alert)
        now = time.monotonic()
        if state == self.last_report and now < self.next_report:
            return

        self.last_report = state
        self.next_report = now + RED_LED_REPORT_INTERVAL
        try:
            pending = RED_LED_STATUS_FILE.with_suffix(".tmp")
            pending.write_text(json.dumps({
                "red_led_on": red_led_on,
                "motor_alert": motor_alert,
                "valid_until": time.time() + RED_LED_REPORT_TTL,
            }), encoding="ascii")
            pending.replace(RED_LED_STATUS_FILE)
        except OSError:
            logging.exception("Could not publish the red LED status")

    def write(self, active_pins):
        self.request.set_values({
            pin: self.active if pin in active_pins else self.inactive for pin in OUTPUT_PINS
        })

    def __enter__(self):
        return self

    def __exit__(self, *_):
        try:
            self.write(set())
        finally:
            self.request.release()
            try:
                RED_LED_STATUS_FILE.unlink(missing_ok=True)
            except OSError:
                logging.exception("Could not remove the red LED status")
