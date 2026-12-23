"""Real elapsed-time age helpers shared by lifecycle and contact queue.

The anchor is a Unix epoch timestamp. Because age is derived from wall-clock
elapsed time, closing the program or turning the computer off does not pause it.
"""
from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Optional

SECONDS_PER_DAY = 86_400


def parse_anchor_epoch(value: object | None, *, fallback_epoch: Optional[float] = None) -> float:
    """Return a stable local-wall-clock anchor as Unix epoch seconds.

    Accepts an epoch, datetime, or the timestamp formats used by the app.
    """
    if isinstance(value, datetime):
        return float(value.timestamp())
    if isinstance(value, (int, float)):
        try:
            epoch = float(value)
        except (TypeError, ValueError):
            epoch = 0.0
        if epoch > 0:
            return epoch
    text = str(value or "").strip()
    if text:
        try:
            epoch = float(text)
        except ValueError:
            epoch = 0.0
        if epoch > 0:
            return epoch
        for parser in (
            datetime.fromisoformat,
            lambda raw: datetime.strptime(raw, "%Y-%m-%d %H:%M:%S"),
            lambda raw: datetime.strptime(raw, "%Y-%m-%d"),
        ):
            try:
                return float(parser(text).timestamp())
            except (TypeError, ValueError):
                continue
    return float(time.time() if fallback_epoch is None else fallback_epoch)


def elapsed_seconds(anchor_epoch: float, *, now_epoch: Optional[float] = None) -> float:
    current = time.time() if now_epoch is None else float(now_epoch)
    return max(0.0, current - float(anchor_epoch))


def full_days(anchor_epoch: float, *, now_epoch: Optional[float] = None) -> int:
    return int(elapsed_seconds(anchor_epoch, now_epoch=now_epoch) // SECONDS_PER_DAY)


def day_number(anchor_epoch: float, *, now_epoch: Optional[float] = None) -> int:
    """Day 1 is the first 24h, Day 2 starts exactly 24h after the anchor."""
    return full_days(anchor_epoch, now_epoch=now_epoch) + 1


def next_day_boundary_epoch(anchor_epoch: float, *, now_epoch: Optional[float] = None) -> float:
    current_day = day_number(anchor_epoch, now_epoch=now_epoch)
    return float(anchor_epoch) + current_day * SECONDS_PER_DAY


def threshold_epoch(anchor_epoch: float, after_full_days: int) -> float:
    """Earliest time after N complete 24-hour periods have elapsed."""
    return float(anchor_epoch) + max(0, int(after_full_days)) * SECONDS_PER_DAY


def threshold_datetime(anchor_epoch: float, after_full_days: int) -> datetime:
    return datetime.fromtimestamp(threshold_epoch(anchor_epoch, after_full_days))


def format_elapsed(anchor_epoch: float, *, now_epoch: Optional[float] = None, include_minutes: bool = True) -> str:
    total = int(elapsed_seconds(anchor_epoch, now_epoch=now_epoch))
    days, remainder = divmod(total, SECONDS_PER_DAY)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if include_minutes:
        return f"{days} д. {hours} ч. {minutes} мин."
    return f"{days} д. {hours} ч."


def remaining_to_full_days(anchor_epoch: float, after_full_days: int, *, now_epoch: Optional[float] = None) -> float:
    return max(0.0, threshold_epoch(anchor_epoch, after_full_days) - (time.time() if now_epoch is None else float(now_epoch)))


def format_remaining(seconds: float) -> str:
    total = max(0, int(math.ceil(seconds)))
    days, remainder = divmod(total, SECONDS_PER_DAY)
    hours, remainder = divmod(remainder, 3600)
    minutes = int(math.ceil(remainder / 60)) if remainder else 0
    if minutes >= 60:
        hours += 1
        minutes = 0
    if hours >= 24:
        days += hours // 24
        hours %= 24
    parts = []
    if days:
        parts.append(f"{days} д.")
    if hours:
        parts.append(f"{hours} ч.")
    if minutes or not parts:
        parts.append(f"{minutes} мин.")
    return " ".join(parts)
