"""Sample the recorder at 100 Hz and persist data before cloud upload."""

from datetime import datetime, timedelta, timezone
import logging
from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from collector_feed import FRAME


SAMPLE_US = 10_000


def from_us(value):
    seconds, microseconds = divmod(value, 1_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=microseconds)


class HistoryCapture:
    def __init__(self, store):
        self.store = store
        self.lock = Lock()
        self.stop = Event()
        self.batches = Queue(maxsize=64)
        self.last_tick = None
        self.last_sample = None
        self.raw = bytearray()
        self.dropped = 0
        self.writer = Thread(target=self.persist, name="history-disk", daemon=True)
        self.uploader = Thread(target=self.sync, name="history-supabase", daemon=True)

    def __enter__(self):
        self.writer.start()
        if self.store.cloud is not None:
            self.uploader.start()
        return self

    def __exit__(self, *_):
        self.discard_window()
        self.stop.set()
        self.writer.join(timeout=8)
        if self.writer.is_alive():
            logging.error("Could not close the local history queue cleanly")
        if self.uploader.is_alive():
            self.uploader.join(timeout=1)

    def stage_sample(self, timestamp_us, values):
        tick = timestamp_us // SAMPLE_US
        with self.lock:
            if tick == self.last_tick:
                return
            self.last_tick = tick
            self.last_sample = monotonic()
            self.raw.extend(FRAME.pack(timestamp_us, *values))

    def complete_window(self, start, end, row, window):
        score = {**row, "reading": {
            "temperature_c": window["temperature_c"],
            "sound_relative_db": window["sound_median_db"],
            "current_a_dc": window["current_median_a"],
            "acceleration_magnitude_m_s2": window["vibration_peak_m_s2"],
            "vibration_dynamic_rms": window["vibration_dynamic_rms"],
        }}
        with self.lock:
            if self.raw:
                # The score is at the window boundary and must fit the archive's half-open range.
                self.enqueue(start, end + timedelta(microseconds=1), bytes(self.raw), [score])
                self.raw.clear()
            self.last_sample = None

    def discard_if_idle(self):
        with self.lock:
            if self.last_sample is not None and monotonic() - self.last_sample >= 6:
                self.raw.clear()
                self.last_sample = None

    def discard_window(self):
        with self.lock:
            self.raw.clear()
            self.last_sample = self.last_tick = None

    def enqueue(self, start, end, raw, scores):
        try:
            self.batches.put_nowait((uuid4().hex, start, end, raw, len(raw) // FRAME.size, scores))
        except Full:
            self.dropped += len(raw) // FRAME.size
            if self.dropped % 5000 < 500 or not raw:
                logging.error("Local history queue is full. Dropped samples so far: %d", self.dropped)

    def persist(self):
        while not self.stop.is_set() or not self.batches.empty():
            try:
                batch = self.batches.get(timeout=0.5)
            except Empty:
                continue
            while True:
                try:
                    self.store.save_batch(*batch)
                    break
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    logging.exception("Could not write the motor history to local disk")
                    if self.stop.wait(3):
                        return

    def sync(self):
        delay = 2
        while not self.stop.is_set():
            try:
                uploaded = self.store.upload_one()
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                logging.warning("Motor history sync failed. Keeping the batch in the local queue. %s", error)
                self.stop.wait(delay)
                delay = min(120, delay * 2)
            else:
                delay = 2
                if not uploaded:
                    self.stop.wait(2)
