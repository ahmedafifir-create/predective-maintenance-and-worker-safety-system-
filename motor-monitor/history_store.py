"""Keep motor telemetry durable on the Pi and synchronize it with Supabase."""

import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import heapq
import json
import logging
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import zlib

from collector_feed import FRAME


CHUNK_PAGE_SIZE = 100
MAX_HISTORY_ROWS = 999
RAW_CACHE_AGE = timedelta(hours=24)
PRUNE_INTERVAL = 3600


def utc_text(value):
    """Normalize a timezone-aware instant for SQLite ordering and RPC calls."""
    if isinstance(value, str):
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("History timestamps need a timezone.")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def bounds(start, end):
    start, end = utc_text(start), utc_text(end)
    if start >= end:
        raise ValueError("History start must be before its end.")
    return start, end


class HistoryCloudError(RuntimeError):
    """A cloud request failed without disclosing its URL parameters or credentials."""


class SupabaseClient:
    def __init__(self, url, api_key, device, token):
        project = urlsplit(url)
        if (project.scheme != "https" or not project.hostname or project.username is not None
                or project.path not in ("", "/") or project.query or project.fragment):
            raise ValueError("Supabase requires an HTTPS project URL.")
        if not all((api_key, device, token)):
            raise ValueError("Supabase needs its API key, device name, and device token.")
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.device = device
        self.token = token

    def rpc(self, procedure, **parameters):
        body = {"p_device": self.device, "p_token": self.token}
        body.update(parameters)
        request = Request(
            f"{self.url}/rest/v1/rpc/{procedure}",
            data=json.dumps(body, allow_nan=False, separators=(",", ":")).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "apikey": self.api_key,
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=8) as response:
                return json.load(response)
        except HTTPError as error:
            message = f"Supabase {procedure} returned HTTP {error.code}."
            if error.fp is not None:
                error.close()
            raise HistoryCloudError(message) from None
        except (URLError, OSError, ValueError):
            raise HistoryCloudError(f"Supabase {procedure} could not be completed.") from None

    def ingest(self, batch_id, start, end, samples, compressed, scores):
        acknowledged = self.rpc(
            "motor_history_ingest",
            p_batch_id=batch_id,
            p_start=start,
            p_end=end,
            p_sample_count=samples,
            p_payload=base64.b64encode(compressed).decode("ascii"),
            p_scores=scores,
        )
        if acknowledged is not True:
            raise HistoryCloudError("Supabase did not confirm the telemetry batch.")

    def scores(self, start, end, limit):
        result = self.rpc("motor_history_scores", p_start=start, p_end=end, p_limit=limit)
        try:
            return [(utc_text(item["payload"]["timestamp_utc"]), item["payload"]) for item in result]
        except (KeyError, TypeError, ValueError):
            raise HistoryCloudError("Supabase returned an invalid history row.") from None

    def chunks(self, start, end):
        after = {}
        previous = None
        while True:
            items = self.rpc(
                "motor_history_chunks", p_start=start, p_end=end, p_limit=CHUNK_PAGE_SIZE, **after
            )
            if not isinstance(items, list):
                raise HistoryCloudError("Supabase returned an invalid training archive page.")
            if not items:
                return
            for item in items:
                try:
                    batch_id = item["batch_id"]
                    first = utc_text(item["start_utc"])
                    last = utc_text(item["end_utc"])
                    payload = "".join(item["compressed_payload"].split())
                    compressed = base64.b64decode(payload, validate=True)
                except (AttributeError, KeyError, TypeError, ValueError):
                    raise HistoryCloudError("Supabase returned an invalid training archive batch.") from None
                identity = (first, batch_id)
                if not isinstance(batch_id, str) or first >= last or (previous is not None and identity <= previous):
                    raise HistoryCloudError("Supabase returned training archive batches out of order.")
                previous = identity
                yield batch_id, first, last, compressed
            if len(items) < CHUNK_PAGE_SIZE:
                return
            after = {"p_after_start": first, "p_after_batch_id": batch_id}


class HistoryStore:
    def __init__(self, path, cloud=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cloud = cloud
        self.upload_lock = Lock()
        self.last_prune = None
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS motor_batches (
                    batch_id TEXT PRIMARY KEY,
                    start_utc TEXT NOT NULL,
                    end_utc TEXT NOT NULL,
                    sample_count INTEGER NOT NULL,
                    compressed BLOB,
                    raw_sha256 BLOB NOT NULL,
                    scores TEXT NOT NULL,
                    uploaded INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS motor_batches_pending ON motor_batches (uploaded);
                CREATE INDEX IF NOT EXISTS motor_batches_raw_start
                    ON motor_batches (start_utc, batch_id) WHERE sample_count > 0;
                CREATE INDEX IF NOT EXISTS motor_batches_cached_end
                    ON motor_batches (end_utc) WHERE sample_count > 0 AND uploaded = 1 AND compressed IS NOT NULL;
                CREATE INDEX IF NOT EXISTS motor_batches_remote_end
                    ON motor_batches (end_utc) WHERE sample_count > 0 AND compressed IS NULL;
                CREATE TABLE IF NOT EXISTS motor_scores (
                    timestamp_utc TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                );
                """
            )

    def connect(self):
        return sqlite3.connect(str(self.path), timeout=5)

    def save_batch(self, batch_id, start, end, raw_bytes, samples, scores):
        start, end = bounds(start, end)
        if not batch_id or samples < 0 or len(raw_bytes) != samples * FRAME.size:
            raise ValueError("Telemetry batch size does not match its sample count.")
        normalized = []
        score_rows = []
        for row in scores:
            timestamp = utc_text(row["timestamp_utc"])
            if not start <= timestamp <= end:
                raise ValueError("A score timestamp falls outside its batch.")
            payload = dict(row, timestamp_utc=timestamp)
            normalized.append(payload)
            score_rows.append((timestamp, json.dumps(payload, allow_nan=False, separators=(",", ":"))))
        if not samples and not normalized:
            raise ValueError("A telemetry batch needs a sample or a score.")
        compressed = zlib.compress(raw_bytes, level=3)
        score_json = json.dumps(normalized, allow_nan=False, separators=(",", ":"))
        digest = sha256(raw_bytes).digest()
        record = (batch_id, start, end, samples, compressed, digest, score_json)
        with closing(self.connect()) as db, db:
            cursor = db.execute(
                """
                INSERT INTO motor_batches
                    (batch_id, start_utc, end_utc, sample_count, compressed, raw_sha256, scores)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(batch_id) DO NOTHING
                """,
                record,
            )
            if not cursor.rowcount:
                previous = db.execute(
                    """
                    SELECT start_utc, end_utc, sample_count, raw_sha256, scores
                    FROM motor_batches WHERE batch_id = ?
                    """,
                    (batch_id,),
                ).fetchone()
                if previous != (start, end, samples, digest, score_json):
                    raise ValueError("A telemetry batch ID was reused for different data.")
                return
            db.executemany(
                """
                INSERT INTO motor_scores (timestamp_utc, payload) VALUES (?, ?)
                ON CONFLICT(timestamp_utc) DO NOTHING
                """,
                score_rows,
            )

    def pending_count(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT count(*) FROM motor_batches WHERE uploaded = 0").fetchone()[0]

    def cloud_removal(self, data, confirm=False):
        """Preview or remove complete remote batches only. Do not change the Pi database."""
        if not self.cloud:
            raise ValueError("Supabase is not configured.")
        start, end = bounds(data.get("start"), data.get("end"))
        if datetime.fromisoformat(end) - datetime.fromisoformat(start) > timedelta(days=1):
            raise ValueError("Select at most 24 hours.")
        revision = data.get("revision") if confirm else None
        if confirm and (not isinstance(revision, str) or not 16 <= len(revision) <= 128):
            raise ValueError("Preview the cloud records again before deleting.")
        with self.upload_lock:
            with closing(self.connect()) as db:
                pending = db.execute(
                    "SELECT count(*) FROM motor_batches WHERE uploaded=0 AND start_utc < ? AND end_utc > ?",
                    (end, start),
                ).fetchone()[0]
            if pending:
                raise HistoryCloudError(f"{pending} batches in this range still need to upload. Wait for sync or select another range.")
            try:
                result = self.cloud.rpc("motor_history_remove", p_start=start, p_end=end, p_revision=revision)
            except HistoryCloudError as exc:
                if confirm:
                    raise HistoryCloudError("Deletion was not confirmed. Preview again to check the current cloud records.") from exc
                raise HistoryCloudError("Cloud preview unavailable. Check Supabase connectivity and the motor_history_remove function. Nothing was deleted.") from exc
            if (not isinstance(result, dict) or result.get("deleted") is not confirm
                    or not all(type(result.get(k)) is int and result[k] >= 0 for k in ("batches", "scores"))
                    or not isinstance(result.get("revision"), str) or not 16 <= len(result["revision"]) <= 128
                    or (confirm and revision != result["revision"])):
                raise HistoryCloudError("Unexpected cloud response. Check the remote records before retrying.")
            return {k: result[k] for k in ("batches", "scores", "deleted", "revision")}

    def upload_one(self):
        if self.cloud is None:
            return False
        with self.upload_lock:
            with closing(self.connect()) as db:
                next_batch = db.execute(
                    """
                    SELECT batch_id, start_utc, end_utc, sample_count, compressed, scores
                    FROM motor_batches WHERE uploaded = 0 ORDER BY rowid LIMIT 1
                    """
                ).fetchone()
            if next_batch is None:
                return False
            batch_id, start, end, samples, compressed, scores = next_batch
            self.cloud.ingest(batch_id, start, end, samples, compressed, json.loads(scores))
            with closing(self.connect()) as db, db:
                db.execute("UPDATE motor_batches SET uploaded = 1 WHERE batch_id = ?", (batch_id,))
            self.prune_uploaded()
            return True

    def prune_uploaded(self):
        now = monotonic()
        if self.last_prune is not None and now - self.last_prune < PRUNE_INTERVAL:
            return
        cutoff = utc_text(datetime.now(timezone.utc) - RAW_CACHE_AGE)
        with closing(self.connect()) as db, db:
            db.execute(
                """
                UPDATE motor_batches SET compressed = NULL
                WHERE sample_count > 0 AND uploaded = 1 AND compressed IS NOT NULL AND end_utc <= ?
                """,
                (cutoff,),
            )
        self.last_prune = now

    def history(self, start, end, limit):
        start, end = bounds(start, end)
        if not 1 <= limit <= MAX_HISTORY_ROWS:
            raise ValueError(f"History limit must be between 1 and {MAX_HISTORY_ROWS}.")
        with closing(self.connect()) as db:
            records = db.execute(
                """
                SELECT timestamp_utc, payload FROM motor_scores
                WHERE timestamp_utc >= ? AND timestamp_utc < ?
                ORDER BY timestamp_utc DESC LIMIT ?
                """,
                (start, end, limit + 1),
            ).fetchall()
        rows = {timestamp: json.loads(payload) for timestamp, payload in records}
        source = "local"
        if self.cloud is not None:
            try:
                remote_rows = dict(self.cloud.scores(start, end, limit + 1))
                if remote_rows or not rows:
                    source = "local+supabase" if rows else "supabase"
                remote_rows.update(rows)
                rows = remote_rows
            except HistoryCloudError as error:
                logging.warning("%s Using history saved on the Pi.", error)
        timestamps = sorted(rows, reverse=True)
        return [rows[timestamp] for timestamp in reversed(timestamps[:limit])], len(timestamps) > limit, source

    def local_chunks(self, start, end):
        after_start, after_id = "", ""
        while True:
            with closing(self.connect()) as db:
                chunks = db.execute(
                    """
                    SELECT batch_id, start_utc, end_utc, compressed
                    FROM motor_batches
                    WHERE sample_count > 0 AND compressed IS NOT NULL AND start_utc < ? AND end_utc > ?
                        AND (start_utc, batch_id) > (?, ?)
                    ORDER BY start_utc, batch_id LIMIT ?
                    """,
                    (end, start, after_start, after_id, CHUNK_PAGE_SIZE),
                ).fetchall()
            if not chunks:
                return
            yield from chunks
            after_id, after_start, _, _ = chunks[-1]

    def available_cloud_chunks(self, start, end, required):
        try:
            yield from self.cloud.chunks(start, end)
        except HistoryCloudError as error:
            if required:
                raise
            logging.warning("%s Using training data saved on the Pi.", error)

    def training_chunks(self, start, end):
        start, end = bounds(start, end)
        local = self.local_chunks(start, end)
        with closing(self.connect()) as db:
            (earliest,) = db.execute(
                "SELECT min(start_utc) FROM motor_batches WHERE sample_count > 0"
            ).fetchone()
            (remote_end,) = db.execute(
                """
                SELECT max(end_utc) FROM motor_batches
                WHERE sample_count > 0 AND compressed IS NULL AND start_utc < ? AND end_utc > ?
                """,
                (end, start),
            ).fetchone()
        if self.cloud is None:
            if remote_end:
                raise HistoryCloudError("The selected range includes older raw data saved in Supabase.")
            yield from local
            return
        cloud_end = min(end, max(earliest or end, remote_end or start))
        if cloud_end <= start:
            yield from local
            return
        previous = None
        intervals = heapq.merge(
            local,
            self.available_cloud_chunks(start, cloud_end, required=remote_end is not None),
            key=lambda chunk: (chunk[1], chunk[0]),
        )
        for chunk in intervals:
            identity = chunk[1], chunk[0]
            if identity != previous:
                yield chunk
                previous = identity
