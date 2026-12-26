"""Read history and stream training CSVs from local and synced data."""

from bisect import bisect_right
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
from math import isfinite
from urllib.parse import parse_qs
import zlib

from collector_feed import FRAME
from features import SENSORS
from history_capture import from_us
from history_store import MAX_HISTORY_ROWS


UTC = timezone.utc


def read_range(query, maximum):
    parameters = parse_qs(query)
    try:
        start, end = [datetime.fromisoformat(parameters[key][0].replace("Z", "+00:00")) for key in ("start", "end")]
    except (KeyError, ValueError):
        raise ValueError("Provide valid start and end times with UTC offsets.") from None
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("History times require UTC offsets.")
    if not timedelta(0) < end - start <= maximum:
        raise ValueError("The selected time range is empty or exceeds the limit.")
    return start.astimezone(UTC), end.astimezone(UTC)


def history_result(store, start, end, thresholds):
    rows, has_more, source = store.history(start, end, MAX_HISTORY_ROWS)
    return {"start": start.isoformat(), "end": end.isoformat(), "thresholds": thresholds,
            "rows": rows, "has_more": has_more, "source": source}


def training_csv(store, start, end):
    rows, _, _ = store.history(start - timedelta(seconds=5), end, 500)
    ordered = sorted((datetime.fromisoformat(row["timestamp_utc"]), row) for row in rows)
    times = [timestamp for timestamp, _ in ordered]
    text = StringIO()
    writer = csv.writer(text)
    writer.writerow(["timestamp_utc", *SENSORS, "model_timestamp_utc", "reconstruction_score", "state", "mode",
                     "warning_forecast_status", "warning_eta_seconds", "warning_crossing_utc",
                     "alert_forecast_status", "alert_eta_seconds", "alert_crossing_utc",
                     "projected_score_per_minute", "fitted_score_at_model_window", "model_quality_flags"])
    yield text.getvalue().encode()

    last_sample = None
    for _, _, _, blob in store.training_chunks(start, end):
        text.seek(0)
        text.truncate(0)
        raw = zlib.decompress(blob)
        for timestamp_us, *values in FRAME.iter_unpack(raw):
            stamp = from_us(timestamp_us)
            if not start <= stamp < end or (last_sample is not None and timestamp_us <= last_sample):
                continue
            last_sample = timestamp_us
            index = bisect_right(times, stamp) - 1
            model = ordered[index][1] if index >= 0 and stamp - times[index] < timedelta(seconds=5) else {}
            predictions = model.get("forecasts", {})
            trend = predictions.get("warning", {})
            writer.writerow([stamp.isoformat(timespec="microseconds"), *(value if isfinite(value) else "" for value in values),
                             model.get("timestamp_utc"), model.get("score"), model.get("state"), model.get("mode"),
                             *(predictions.get(level, {}).get(field) for level in ("warning", "alert")
                               for field in ("status", "eta_seconds", "crossing_utc")),
                             trend.get("score_per_minute"), trend.get("fitted_score_at_selection"), model.get("quality_flags")])
        if text.tell():
            yield text.getvalue().encode()
