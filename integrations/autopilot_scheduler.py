"""Persistent local-time scheduler for Telegram Account Manager autopilot.

The scheduler does not execute Telegram actions itself.  It only assigns and
persists execution times inside a configured daily working window.  The host
application decides which task kinds are allowed and supplies the executors.
"""
from __future__ import annotations

import json
import random
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional


ACTIVE_STATUSES = {"scheduled", "running"}
TERMINAL_STATUSES = {"complete", "cancelled", "failed"}


@dataclass
class ScheduledTask:
    task_id: str
    account_id: str
    kind: str
    label: str
    scheduled_at: str
    status: str = "scheduled"
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    attempts: int = 0
    error: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def scheduled_datetime(self) -> datetime:
        return datetime.fromisoformat(self.scheduled_at)


@dataclass
class SchedulerState:
    tasks: list[ScheduledTask] = field(default_factory=list)


class AutopilotScheduler:
    """Persistent per-account task scheduler inside a daily local-time window."""

    def __init__(
        self,
        state_path: str | Path,
        *,
        window_start: str = "12:00",
        window_end: str = "20:00",
        spread_bucket_seconds: float = 60,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.window_start = self._normalise_hhmm(window_start)
        self.window_end = self._normalise_hhmm(window_end)
        self.spread_bucket_seconds = self._normalise_spread_seconds(spread_bucket_seconds)
        self._rng = rng if rng is not None else random.SystemRandom()
        self._lock = threading.RLock()
        self._batch_depth = 0
        self._batch_dirty = False
        self._recovered_from_backup = False
        self.state = self._load()
        self._task_by_id: dict[str, ScheduledTask] = {}
        self._active_by_key: dict[tuple[str, str], ScheduledTask] = {}
        self._rebuild_indexes()
        if self._recovered_from_backup:
            self._write_state_file(make_backup=False)

    @staticmethod
    def _normalise_hhmm(value: str) -> str:
        text = str(value or "").strip()
        try:
            hour_text, minute_text = text.split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        except (ValueError, TypeError):
            raise ValueError("time must use HH:MM format")
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError("time must use HH:MM format")
        return f"{hour:02d}:{minute:02d}"

    @staticmethod
    def _normalise_spread_seconds(value: object) -> int:
        try:
            seconds = int(float(value))
        except (TypeError, ValueError):
            seconds = 60
        return max(0, min(3600, seconds))

    def set_spread_bucket_seconds(self, value: object) -> None:
        """Set how densely new scheduled starts are balanced across the work window.

        0 restores the legacy fully-random placement. Positive values split the
        window into buckets and prefer the least occupied bucket.
        """
        with self._lock:
            self.spread_bucket_seconds = self._normalise_spread_seconds(value)

    @staticmethod
    def _parse_hhmm(value: str) -> dt_time:
        hour, minute = (int(part) for part in value.split(":", 1))
        return dt_time(hour=hour, minute=minute)

    @property
    def _backup_path(self) -> Path:
        return self.state_path.with_suffix(f"{self.state_path.suffix}.bak")

    @staticmethod
    def _read_payload(path: Path) -> dict:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("scheduler state root must be an object")
        return raw

    def _load(self) -> SchedulerState:
        raw = None
        if self.state_path.exists():
            try:
                raw = self._read_payload(self.state_path)
            except (OSError, json.JSONDecodeError, ValueError):
                raw = None
        if raw is None and self._backup_path.exists():
            try:
                raw = self._read_payload(self._backup_path)
                self._recovered_from_backup = True
            except (OSError, json.JSONDecodeError, ValueError):
                raw = None
        if raw is None:
            return SchedulerState()
        tasks: list[ScheduledTask] = []
        for item in raw.get("tasks", []):
            if not isinstance(item, dict):
                continue
            try:
                task = ScheduledTask(**item)
                if task.status == "running":
                    task.status = "scheduled"
                    task.error = "recovered after application restart"
                    task.updated_at = datetime.now().isoformat(timespec="seconds")
                tasks.append(task)
            except (TypeError, ValueError):
                continue
        return SchedulerState(tasks=tasks)

    def _rebuild_indexes(self) -> None:
        self._task_by_id = {}
        self._active_by_key = {}
        for task in self.state.tasks:
            self._task_by_id[str(task.task_id)] = task
            if task.status not in ACTIVE_STATUSES:
                continue
            key = (str(task.account_id), str(task.kind))
            previous = self._active_by_key.get(key)
            if previous is None or task.scheduled_at < previous.scheduled_at:
                self._active_by_key[key] = task

    def _index_new_task(self, task: ScheduledTask) -> None:
        self._task_by_id[str(task.task_id)] = task
        if task.status in ACTIVE_STATUSES:
            self._active_by_key[(str(task.account_id), str(task.kind))] = task

    def _drop_active_index(self, task: ScheduledTask) -> None:
        key = (str(task.account_id), str(task.kind))
        if self._active_by_key.get(key) is task:
            self._active_by_key.pop(key, None)

    def _write_state_file(self, *, make_backup: bool = True) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "tasks": [asdict(task) for task in self.state.tasks],
        }
        tmp = self.state_path.with_suffix(f"{self.state_path.suffix}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        if make_backup and self.state_path.exists():
            try:
                self._read_payload(self.state_path)
                self.state_path.replace(self._backup_path)
            except Exception:
                pass
        tmp.replace(self.state_path)
        self._batch_dirty = False

    def _save(self) -> None:
        with self._lock:
            if self._batch_depth > 0:
                self._batch_dirty = True
                return
            self._write_state_file()

    @contextmanager
    def batch_update(self):
        """Collapse many scheduler mutations into at most one disk write."""
        with self._lock:
            self._batch_depth += 1
        try:
            yield self
        finally:
            with self._lock:
                self._batch_depth = max(0, self._batch_depth - 1)
                if self._batch_depth == 0 and self._batch_dirty:
                    self._write_state_file()

    def set_window(
        self,
        window_start: str,
        window_end: str,
        *,
        reschedule_active: bool = False,
        now: Optional[datetime] = None,
    ) -> None:
        start = self._normalise_hhmm(window_start)
        end = self._normalise_hhmm(window_end)
        with self._lock:
            changed = start != self.window_start or end != self.window_end
            self.window_start, self.window_end = start, end
            if changed and reschedule_active:
                current = now or datetime.now()
                for task in self.state.tasks:
                    if task.status != "scheduled":
                        continue
                    not_before = self._metadata_not_before(task) or current
                    task.scheduled_at = self._choose_slot(current, not_before).isoformat(timespec="seconds")
                    task.updated_at = current.isoformat(timespec="seconds")
                self._save()

    def _window_bounds(self, instant: datetime) -> tuple[datetime, datetime]:
        """Return the window containing *instant* or the next window after it."""
        start_t = self._parse_hhmm(self.window_start)
        end_t = self._parse_hhmm(self.window_end)
        today = instant.date()
        start_today = datetime.combine(today, start_t)
        end_today = datetime.combine(today, end_t)

        if start_t < end_t:
            if instant <= end_today:
                return start_today, end_today
            tomorrow = today + timedelta(days=1)
            return datetime.combine(tomorrow, start_t), datetime.combine(tomorrow, end_t)

        # Overnight window, e.g. 20:00-02:00.
        if start_t > end_t:
            if instant.time() >= start_t:
                return start_today, datetime.combine(today + timedelta(days=1), end_t)
            if instant.time() <= end_t:
                return datetime.combine(today - timedelta(days=1), start_t), end_today
            return start_today, datetime.combine(today + timedelta(days=1), end_t)

        # Equal times mean a full 24-hour window starting at this clock time.
        if instant >= start_today:
            return start_today, start_today + timedelta(days=1)
        previous = start_today - timedelta(days=1)
        return previous, start_today

    def is_within_window(self, instant: Optional[datetime] = None) -> bool:
        current = instant or datetime.now()
        start, end = self._window_bounds(current)
        return start <= current <= end

    def next_window(self, instant: Optional[datetime] = None) -> tuple[datetime, datetime]:
        current = instant or datetime.now()
        start, end = self._window_bounds(current)
        if current <= end:
            return start, end
        probe = end + timedelta(seconds=1)
        return self._window_bounds(probe)

    def _choose_slot(self, now: datetime, not_before: datetime) -> datetime:
        candidate = max(now, not_before)
        start, end = self._window_bounds(candidate)
        earliest = max(candidate, start)
        if earliest > end:
            start, end = self._window_bounds(end + timedelta(seconds=1))
            earliest = start

        span_seconds = max(0, int((end - earliest).total_seconds()))
        bucket_seconds = int(self.spread_bucket_seconds or 0)
        if span_seconds <= 0:
            return earliest.replace(microsecond=0)
        if bucket_seconds <= 0:
            offset = self._rng.randint(0, span_seconds)
            return (earliest + timedelta(seconds=offset)).replace(microsecond=0)

        # Balance new starts across the daily window. This reduces random bursts
        # when hundreds of accounts/tasks are planned at once, while still
        # keeping a random second inside the selected bucket.
        window_seconds = max(0, int((end - start).total_seconds()))
        first_bucket = max(0, int((earliest - start).total_seconds()) // bucket_seconds)
        last_bucket = max(first_bucket, window_seconds // bucket_seconds)

        counts: dict[int, int] = {}
        for task in self.state.tasks:
            if task.status not in ACTIVE_STATUSES:
                continue
            try:
                scheduled = task.scheduled_datetime()
            except ValueError:
                continue
            if not (start <= scheduled <= end):
                continue
            bucket = max(0, int((scheduled - start).total_seconds()) // bucket_seconds)
            counts[bucket] = counts.get(bucket, 0) + 1

        buckets = list(range(first_bucket, last_bucket + 1))
        if not buckets:
            offset = self._rng.randint(0, span_seconds)
            return (earliest + timedelta(seconds=offset)).replace(microsecond=0)

        lightest = min(counts.get(bucket, 0) for bucket in buckets)
        choices = [bucket for bucket in buckets if counts.get(bucket, 0) == lightest]
        chosen = self._rng.choice(choices)

        bucket_start = max(
            earliest,
            start + timedelta(seconds=chosen * bucket_seconds),
        )
        bucket_end = min(
            end,
            start + timedelta(seconds=((chosen + 1) * bucket_seconds) - 1),
        )
        if bucket_end < bucket_start:
            bucket_end = bucket_start
        local_span = max(0, int((bucket_end - bucket_start).total_seconds()))
        offset = self._rng.randint(0, local_span) if local_span else 0
        return (bucket_start + timedelta(seconds=offset)).replace(microsecond=0)

    @staticmethod
    def _metadata_not_before(task: ScheduledTask) -> Optional[datetime]:
        value = task.metadata.get("not_before") if isinstance(task.metadata, dict) else None
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None

    def active_tasks(self, account_id: Optional[str] = None) -> list[ScheduledTask]:
        with self._lock:
            tasks = [task for task in self.state.tasks if task.status in ACTIVE_STATUSES]
            if account_id is not None:
                tasks = [task for task in tasks if task.account_id == str(account_id)]
            return sorted(tasks, key=lambda task: task.scheduled_at)

    def get_active(self, account_id: str, kind: str) -> Optional[ScheduledTask]:
        key = (str(account_id), str(kind))
        with self._lock:
            task = self._active_by_key.get(key)
            if task is not None and task.status in ACTIVE_STATUSES:
                return task
            self._active_by_key.pop(key, None)
            return None

    def ensure_task(
        self,
        account_id: str,
        kind: str,
        label: str,
        *,
        now: Optional[datetime] = None,
        not_before: Optional[datetime] = None,
        metadata: Optional[dict[str, Any]] = None,
        plan_token: str = "",
    ) -> ScheduledTask:
        current = now or datetime.now()
        earliest = not_before or current
        account_id, kind = str(account_id), str(kind)
        meta = dict(metadata or {})
        meta["not_before"] = earliest.isoformat(timespec="seconds")
        if plan_token:
            meta["plan_token"] = str(plan_token)

        with self._lock:
            existing = self.get_active(account_id, kind)
            if existing is not None:
                old_token = str(existing.metadata.get("plan_token", ""))
                needs_reschedule = bool(plan_token and old_token != str(plan_token))
                try:
                    scheduled = existing.scheduled_datetime()
                except ValueError:
                    needs_reschedule = True
                    scheduled = current
                if scheduled < earliest:
                    needs_reschedule = True
                if not self._time_fits_window(scheduled):
                    needs_reschedule = True
                desired_label = str(label)
                desired_metadata = dict(existing.metadata)
                desired_metadata.update(meta)
                changed = existing.label != desired_label or existing.metadata != desired_metadata
                existing.label = desired_label
                existing.metadata = desired_metadata
                if needs_reschedule and existing.status == "scheduled":
                    new_time = self._choose_slot(current, earliest).isoformat(timespec="seconds")
                    if existing.scheduled_at != new_time:
                        existing.scheduled_at = new_time
                        changed = True
                if changed:
                    existing.updated_at = current.isoformat(timespec="seconds")
                    self._save()
                return existing

            task = ScheduledTask(
                task_id=uuid.uuid4().hex,
                account_id=account_id,
                kind=kind,
                label=str(label),
                scheduled_at=self._choose_slot(current, earliest).isoformat(timespec="seconds"),
                metadata=meta,
            )
            self.state.tasks.append(task)
            self._index_new_task(task)
            self._save()
            return task

    def _time_fits_window(self, instant: datetime) -> bool:
        start, end = self._window_bounds(instant)
        return start <= instant <= end

    def cancel(self, task_id: str, reason: str = "no longer applicable") -> bool:
        with self._lock:
            task = self.by_id(task_id)
            if task is None or task.status not in ACTIVE_STATUSES:
                return False
            task.status = "cancelled"
            self._drop_active_index(task)
            task.error = str(reason)
            task.updated_at = datetime.now().isoformat(timespec="seconds")
            self._save()
            return True

    def cancel_account_kinds_except(self, account_id: str, allowed_kinds: Iterable[str]) -> int:
        allowed = {str(kind) for kind in allowed_kinds}
        changed = 0
        with self._lock:
            for task in self.state.tasks:
                if task.account_id != str(account_id) or task.status not in ACTIVE_STATUSES:
                    continue
                if task.kind in allowed:
                    continue
                task.status = "cancelled"
                self._drop_active_index(task)
                task.error = "task no longer applicable"
                task.updated_at = datetime.now().isoformat(timespec="seconds")
                changed += 1
            if changed:
                self._save()
        return changed

    def by_id(self, task_id: str) -> Optional[ScheduledTask]:
        with self._lock:
            return self._task_by_id.get(str(task_id))

    def defer_overdue_outside_window(self, now: Optional[datetime] = None) -> int:
        current = now or datetime.now()
        if self.is_within_window(current):
            return 0
        changed = 0
        with self._lock:
            for task in self.state.tasks:
                if task.status != "scheduled":
                    continue
                try:
                    scheduled = task.scheduled_datetime()
                except ValueError:
                    scheduled = current
                if scheduled > current:
                    continue
                not_before = max(current, self._metadata_not_before(task) or current)
                task.scheduled_at = self._choose_slot(current, not_before).isoformat(timespec="seconds")
                task.updated_at = current.isoformat(timespec="seconds")
                changed += 1
            if changed:
                self._save()
        return changed

    def due(self, now: Optional[datetime] = None, *, limit: Optional[int] = None) -> list[ScheduledTask]:
        current = now or datetime.now()
        if not self.is_within_window(current):
            return []
        with self._lock:
            tasks = [
                task for task in self.state.tasks
                if task.status == "scheduled" and task.scheduled_datetime() <= current
            ]
        tasks.sort(key=lambda task: task.scheduled_at)
        return tasks[:limit] if limit is not None else tasks

    def next_task(self, account_id: str) -> Optional[ScheduledTask]:
        tasks = self.active_tasks(account_id)
        return tasks[0] if tasks else None

    def next_global(self) -> Optional[ScheduledTask]:
        tasks = self.active_tasks()
        return tasks[0] if tasks else None

    def mark_running(self, task_id: str) -> Optional[ScheduledTask]:
        with self._lock:
            task = self.by_id(task_id)
            if task is None or task.status != "scheduled":
                return None
            task.status = "running"
            task.attempts += 1
            task.error = None
            task.updated_at = datetime.now().isoformat(timespec="seconds")
            self._save()
            return task

    def mark_complete(self, task_id: str) -> bool:
        with self._lock:
            task = self.by_id(task_id)
            if task is None:
                return False
            task.status = "complete"
            self._drop_active_index(task)
            task.error = None
            task.updated_at = datetime.now().isoformat(timespec="seconds")
            self._save()
            return True

    def mark_failed(
        self,
        task_id: str,
        error: object,
        *,
        retry_after_seconds: Optional[float] = None,
        max_attempts: int = 3,
        now: Optional[datetime] = None,
    ) -> bool:
        current = now or datetime.now()
        with self._lock:
            task = self.by_id(task_id)
            if task is None:
                return False
            task.error = str(error)[:1000]
            task.updated_at = current.isoformat(timespec="seconds")
            if task.attempts < max(1, int(max_attempts)) and retry_after_seconds is not None:
                task.status = "scheduled"
                earliest = current + timedelta(seconds=max(0.0, float(retry_after_seconds)))
                task.metadata["not_before"] = earliest.isoformat(timespec="seconds")
                task.scheduled_at = self._choose_slot(current, earliest).isoformat(timespec="seconds")
            else:
                task.status = "failed"
                self._drop_active_index(task)
            self._save()
            return True

    def prune(self, keep_days: int = 30, now: Optional[datetime] = None) -> int:
        current = now or datetime.now()
        cutoff = current - timedelta(days=max(1, int(keep_days)))
        before = len(self.state.tasks)
        with self._lock:
            kept = []
            for task in self.state.tasks:
                if task.status in ACTIVE_STATUSES:
                    kept.append(task)
                    continue
                try:
                    updated = datetime.fromisoformat(task.updated_at)
                except ValueError:
                    updated = current
                if updated >= cutoff:
                    kept.append(task)
            self.state.tasks = kept
            removed = before - len(kept)
            if removed:
                self._rebuild_indexes()
                self._save()
        return removed

    def snapshot(self) -> dict[str, Any]:
        tasks = self.active_tasks()
        return {
            "window_start": self.window_start,
            "window_end": self.window_end,
            "spread_bucket_seconds": self.spread_bucket_seconds,
            "active": len(tasks),
            "scheduled": sum(1 for task in tasks if task.status == "scheduled"),
            "running": sum(1 for task in tasks if task.status == "running"),
            "next": asdict(tasks[0]) if tasks else None,
        }
