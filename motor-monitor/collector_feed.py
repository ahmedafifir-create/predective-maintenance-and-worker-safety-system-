"""Send batches of the collector's normal raw samples over loopback."""

import socket
from struct import Struct, error as StructError
from time import monotonic_ns, time_ns


FEED_PORT = 8776
FRAME = Struct("<q7d")
MAGIC = b"MM01"
MAX_FRAMES = 24
FLUSH_INTERVAL = 0.05
MISSING = float("nan")


class LiveFeed:
    def __init__(self, port=FEED_PORT):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.setblocking(False)
        self.address = ("127.0.0.1", port)
        self.batch = bytearray()
        self.frames = 0
        self.started = 0.0

    def append(self, _collector_timestamp_us, values, measured_at):
        if not self.frames:
            self.started = measured_at
        # The collector's epoch offset is fixed at startup. Use the Pi's current
        # wall clock for the monitor so this feed follows NTP corrections.
        measurement_age_us = monotonic_ns() // 1000 - round(measured_at * 1_000_000)
        timestamp_us = time_ns() // 1000 - measurement_age_us
        try:
            self.batch.extend(FRAME.pack(timestamp_us, *(MISSING if value is None else value for value in values)))
        except (TypeError, StructError, OverflowError):
            return
        self.frames += 1
        if self.frames >= MAX_FRAMES or measured_at - self.started >= FLUSH_INTERVAL:
            try:
                self.socket.sendto(MAGIC + self.batch, self.address)
            except OSError:
                # Live monitoring must never stall or stop the data collector.
                pass
            finally:
                self.batch.clear()
                self.frames = 0
