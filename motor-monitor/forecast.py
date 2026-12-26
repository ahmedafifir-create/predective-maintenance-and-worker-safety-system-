"""Estimate live motor threshold crossings from a shared causal score trend."""

from datetime import datetime, timedelta, timezone
from math import ceil, isfinite
from statistics import median
from typing import Dict, Mapping, Sequence


WINDOW_SECONDS = 5
MIN_HISTORY_SECONDS = 60
HISTORY_WINDOWS = MIN_HISTORY_SECONDS // WINDOW_SECONDS
LIVE_SECONDS = 24 * 60 * 60
ARCHIVE_HORIZON_SECONDS = 120
MAX_FIT_POINTS = 36


def _trend_points(scores):
    """Represent long runs by time-bucket medians before estimating pairwise slopes."""
    count = len(scores)
    groups = min(count, MAX_FIT_POINTS)
    levels, offsets = [], []
    for i in range(groups):
        start, end = i * count // groups, (i + 1) * count // groups
        levels.append(median(scores[start:end]))
        offsets.append(((start + end - 1) / 2 - (count - 1)) * WINDOW_SECONDS)
    return levels, offsets


def _projection(status, slope=None, level=None, eta=None, timestamp=None, crossing_offset=None):
    return {
        "status": status,
        "eta_seconds": eta,
        "crossing_utc": timestamp.isoformat() if timestamp is not None else None,
        "score_per_minute": slope * 60 if slope is not None else None,
        "fitted_score_at_selection": level,
        "crossing_offset_seconds": crossing_offset,
    }


def forecast_thresholds(
    history: Sequence[float], now: datetime, thresholds: Mapping[str, float], *,
    horizon_seconds=None, retain_offsets=False
) -> Dict[str, dict]:
    """Use trailing 5-second scores from one run, with history reset on gaps."""
    if now.utcoffset() is None:
        raise ValueError("The score timestamp must include its timezone.")
    now = now.astimezone(timezone.utc)
    if any(not isfinite(threshold) or threshold <= 0 for threshold in thresholds.values()):
        raise ValueError("Score thresholds must be finite and positive.")

    scores = []
    for score in reversed(history):
        if score is None or not isfinite(score):
            break
        scores.append(float(score))
        if len(scores) == LIVE_SECONDS // WINDOW_SECONDS:
            break
    if horizon_seconds is None:
        horizon_seconds = len(scores) * WINDOW_SECONDS
    if not 0 <= horizon_seconds <= LIVE_SECONDS:
        raise ValueError("The forecast must be within the live history limit.")
    if len(scores) < HISTORY_WINDOWS:
        return {
            name: _projection("reached", eta=0) if scores and scores[0] >= threshold
            else _projection("insufficient_history")
            for name, threshold in thresholds.items()
        }

    latest = scores[0]
    scores.reverse()
    scores, offsets = _trend_points(scores)
    slopes = [
        (scores[end] - scores[start]) / (offsets[end] - offsets[start])
        for start in range(len(scores))
        for end in range(start + 1, len(scores))
    ]
    slope = median(slopes)
    level = median(score - slope * offset for score, offset in zip(scores, offsets))
    residuals = [score - (level + slope * offset) for score, offset in zip(scores, offsets)]
    central_residual = median(residuals)
    noise = 1.4826 * median(abs(residual - central_residual) for residual in residuals)
    half = len(scores) // 2
    sustained_rise = (
        sum(value > 0 for value in slopes) / len(slopes) >= 2 / 3
        and median(scores[half:]) > median(scores[:half])
    )

    projections = {}
    for name, threshold in thresholds.items():
        if latest >= threshold:
            projections[name] = _projection("reached", slope=slope, level=level, eta=0)
            continue
        reliable_rise = (
            sustained_rise
            and slope * -offsets[0] > max(0.02 * threshold, 2 * noise)
            and abs(latest - level) <= max(0.04 * threshold, 3 * noise)
        )
        if not reliable_rise or level >= threshold:
            projections[name] = _projection("no_rising_trend", slope=slope, level=level)
            continue

        seconds = (threshold - level) / slope
        eta = max(1, ceil(round(seconds / WINDOW_SECONDS, 10))) * WINDOW_SECONDS
        if eta > horizon_seconds:
            # A fixed Live view may cover more time than this particular run.
            offset = seconds if retain_offsets and eta <= LIVE_SECONDS else None
            projections[name] = _projection("beyond_horizon", slope=slope, level=level, crossing_offset=offset)
            continue
        projections[name] = _projection(
            "estimated", slope=slope, level=level, eta=eta,
            timestamp=now + timedelta(seconds=eta), crossing_offset=seconds,
        )
    return projections
