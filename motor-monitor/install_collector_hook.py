"""Connect the existing Pi collector to the read-only loopback dashboard feed."""

import argparse
import os
from pathlib import Path
import stat


FEED_SOURCE = Path(__file__).with_name("collector_feed.py")
IMPORT = '''from datasets import DatasetRecorder

try:
    from motor_monitor_feed import LiveFeed
except ImportError:
    LiveFeed = None
'''
ORIGINAL_CALLBACK = '''def record_acceleration(recorder, sources, measured_at, sample):
    timestamp_us = round((CLOCK_OFFSET + measured_at) * 1_000_000)
    recorder.append(timestamp_us, chain(latest_sensor_values(sources), sample), measured_at)
'''
LIVE_CALLBACK = '''def record_acceleration(recorder, sources, measured_at, sample, live_feed=None):
    timestamp_us = round((CLOCK_OFFSET + measured_at) * 1_000_000)
    if live_feed is None:
        recorder.append(timestamp_us, chain(latest_sensor_values(sources), sample), measured_at)
    else:
        values = (*latest_sensor_values(sources), *sample)
        recorder.append(timestamp_us, values, measured_at)
        live_feed.append(timestamp_us, values, measured_at)
'''
SETUP = '''    live_feed = None
    if args.current_mode == "dc" and LiveFeed is not None:
        try:
            live_feed = LiveFeed()
        except OSError as error:
            logging.warning("Maintenance monitor feed unavailable: %s", error)
    record_sample = partial(record_acceleration, recorder, sources, live_feed=live_feed)
'''


def install(collector):
    source = collector / "dashboard.py"
    previous = source.read_text(encoding="utf-8")
    installed = "from motor_monitor_feed import LiveFeed" in previous
    if installed:
        if LIVE_CALLBACK not in previous or SETUP not in previous:
            raise ValueError("The collector feed hook is present but differs from the expected integration.")
    else:
        updated = previous
        replacements = (
            ("from datasets import DatasetRecorder\n", IMPORT),
            (ORIGINAL_CALLBACK, LIVE_CALLBACK),
            ("    record_sample = partial(record_acceleration, recorder, sources)\n", SETUP),
        )
        for old, new in replacements:
            if updated.count(old) != 1:
                raise ValueError("Collector code changed. Review the integration before installing.")
            updated = updated.replace(old, new, 1)
        compile(updated, str(source), "exec")
        backup = collector / "dashboard.py.before-motor-monitor"
        if not backup.exists():
            with backup.open("xb") as handle:
                handle.write(source.read_bytes())
        elif backup.read_bytes() != source.read_bytes():
            raise ValueError("The original collector backup differs from the current source.")

    pending_feed = collector / ".motor_monitor_feed.py.pending"
    pending_feed.write_bytes(FEED_SOURCE.read_bytes())
    os.replace(pending_feed, collector / "motor_monitor_feed.py")
    if not installed:
        pending_source = collector / ".dashboard.py.motor-monitor.pending"
        pending_source.write_text(updated, encoding="utf-8")
        pending_source.chmod(stat.S_IMODE(source.stat().st_mode))
        os.replace(pending_source, source)
    print("Collector feed hook installed. Restart the collector when the dataset recorder is idle.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collector", type=Path)
    install(parser.parse_args().collector)
