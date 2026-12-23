"""Persistent per-account contact queue with independent daily state.

The host application supplies the already-authorized executor. Queue state never
contains credentials or Telegram client objects.
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Optional

from tam.domain.age import (
    day_number as real_day_number,
    next_day_boundary_epoch,
    parse_anchor_epoch,
)


class OperationStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    PAUSED = "paused"


class DeferredOperation(RuntimeError):
    """Host-level gate: operation is valid but cannot run yet.

    Deferred operations do not consume retry attempts. ``retry_at`` is an
    optional epoch timestamp used by the host scheduler to choose the next
    legal time.
    """

    def __init__(self, message: str, retry_at: float | None = None) -> None:
        super().__init__(message)
        self.retry_at = float(retry_at) if retry_at is not None else None


@dataclass
class Operation:
    operation_id: str
    account_id: str
    contact_id: str
    status: OperationStatus = OperationStatus.PENDING
    attempts: int = 0
    error: Optional[str] = None
    updated_at: float = field(default_factory=time.time)


@dataclass
class QueueState:
    operations: list[Operation] = field(default_factory=list)
    daily_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    daily_limits: dict[str, dict[str, int]] = field(default_factory=dict)
    account_started_at: dict[str, str] = field(default_factory=dict)
    next_ready_at: dict[str, float] = field(default_factory=dict)
    target_pool: list[str] = field(default_factory=list)
    paused: bool = False
    pause_reason: Optional[str] = None


class ContactQueue:
    """Resumable queue with independent per-account day, quota and timer."""

    def __init__(
        self,
        state_path: str | Path,
        *,
        daily_limit: int = 3,
        delay_seconds: float = 3600,
        max_attempts: int = 2,
        daily_min: int | None = None,
        daily_max: int | None = None,
        delay_min_seconds: float | None = None,
        delay_max_seconds: float | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.daily_min = int(daily_min if daily_min is not None else daily_limit)
        self.daily_max = int(daily_max if daily_max is not None else daily_limit)
        self.delay_min_seconds = float(delay_min_seconds if delay_min_seconds is not None else delay_seconds)
        self.delay_max_seconds = float(delay_max_seconds if delay_max_seconds is not None else delay_seconds)
        self.max_attempts = int(max_attempts)
        self._validate()
        self.state = self._load()
        self._run_lock = None
        self._operation_by_pair = {}
        self._operations_by_account = {}
        self._lazy_allowed = None
        self._rebuild_operation_indexes()

    def _rebuild_operation_indexes(self) -> None:
        by_pair = {}
        by_account = {}
        for operation in self.state.operations:
            by_pair[(str(operation.account_id), str(operation.contact_id))] = operation
            by_account.setdefault(str(operation.account_id), []).append(operation)
        self._operation_by_pair = by_pair
        self._operations_by_account = by_account

    def _index_operation(self, operation: Operation) -> None:
        key = (str(operation.account_id), str(operation.contact_id))
        self._operation_by_pair[key] = operation
        self._operations_by_account.setdefault(str(operation.account_id), []).append(operation)

    def _validate(self) -> None:
        if self.daily_min < 1 or self.daily_max < self.daily_min:
            raise ValueError("daily range must satisfy 1 <= min <= max")
        if self.delay_min_seconds < 0 or self.delay_max_seconds < self.delay_min_seconds:
            raise ValueError("delay range must satisfy 0 <= min <= max")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")

    @property
    def daily_limit(self) -> int:
        return self.daily_max

    @daily_limit.setter
    def daily_limit(self, value: int) -> None:
        self.daily_min = self.daily_max = int(value)
        self._validate()

    @property
    def delay_seconds(self) -> float:
        return self.delay_max_seconds

    @delay_seconds.setter
    def delay_seconds(self, value: float) -> None:
        self.delay_min_seconds = self.delay_max_seconds = float(value)
        self._validate()

    @property
    def _backup_path(self) -> Path:
        return self.state_path.with_suffix(f"{self.state_path.suffix}.bak")

    @staticmethod
    def _read_raw(path: Path) -> dict:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("contact queue state root must be an object")
        return raw

    def _load(self) -> QueueState:
        raw = None
        for candidate in (self.state_path, self._backup_path):
            if not candidate.exists():
                continue
            try:
                raw = self._read_raw(candidate)
                break
            except (OSError, json.JSONDecodeError, ValueError):
                continue
        if raw is None:
            return QueueState()
        operations = []
        for item in raw.get("operations", []):
            if not isinstance(item, dict):
                continue
            try:
                operations.append(Operation(**{**item, "status": OperationStatus(item["status"])}))
            except (TypeError, ValueError, KeyError):
                continue
        return QueueState(
            operations=operations,
            daily_counts={str(a): {str(d): int(c) for d, c in days.items()} for a, days in raw.get("daily_counts", {}).items()},
            daily_limits={str(a): {str(d): int(c) for d, c in days.items()} for a, days in raw.get("daily_limits", {}).items()},
            account_started_at={str(a): str(v) for a, v in raw.get("account_started_at", {}).items()},
            next_ready_at={str(a): float(v) for a, v in raw.get("next_ready_at", {}).items()},
            target_pool=list(dict.fromkeys(str(x).strip() for x in raw.get("target_pool", []) if str(x).strip())),
            paused=bool(raw.get("paused", False)),
            pause_reason=raw.get("pause_reason"),
        )

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "operations": [{**asdict(op), "status": op.status.value} for op in self.state.operations],
            "daily_counts": self.state.daily_counts,
            "daily_limits": self.state.daily_limits,
            "account_started_at": self.state.account_started_at,
            "next_ready_at": self.state.next_ready_at,
            "target_pool": self.state.target_pool,
            "paused": self.state.paused,
            "pause_reason": self.state.pause_reason,
        }
        tmp = self.state_path.with_suffix(f"{self.state_path.suffix}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        if self.state_path.exists():
            try:
                self._read_raw(self.state_path)
                self.state_path.replace(self._backup_path)
            except Exception:
                pass
        tmp.replace(self.state_path)

    @staticmethod
    def _normalise_started_at(value: object | None) -> str:
        return datetime.fromtimestamp(parse_anchor_epoch(value)).isoformat(timespec="seconds")

    def register_accounts(self, account_ids: Iterable[str], started_at: Optional[dict[str, object]] = None) -> None:
        """Register accounts and keep their age anchor aligned with the main account record."""
        started_at = started_at or {}
        changed = False
        for account_id in dict.fromkeys(str(x).strip() for x in account_ids if str(x).strip()):
            provided = started_at.get(account_id)
            if provided is not None:
                normalized = self._normalise_started_at(provided)
                if self.state.account_started_at.get(account_id) != normalized:
                    self.state.account_started_at[account_id] = normalized
                    changed = True
            elif account_id not in self.state.account_started_at:
                self.state.account_started_at[account_id] = self._normalise_started_at(None)
                changed = True
        if changed:
            self._save()

    def _started_epoch(self, account_id: str) -> float:
        account_id = str(account_id)
        started = self.state.account_started_at.get(account_id)
        if not started:
            self.register_accounts([account_id])
            started = self.state.account_started_at[account_id]
        return parse_anchor_epoch(started)

    def account_day(self, account_id: str, now: Optional[datetime] = None) -> int:
        current = now or datetime.now()
        return real_day_number(self._started_epoch(account_id), now_epoch=current.timestamp())

    def _daily_key(self, account_id: str, now: Optional[datetime] = None) -> str:
        """Quota bucket follows the account's own exact 24-hour day, not midnight."""
        current = now or datetime.now()
        day = self.account_day(account_id, current)
        key = f"age-day-{day:06d}"

        # One-time compatibility bridge: if the old calendar bucket has activity,
        # carry it into the current real-age bucket so an update cannot reset quota.
        legacy = current.date().isoformat()
        changed = False
        counts = self.state.daily_counts.setdefault(str(account_id), {})
        limits = self.state.daily_limits.setdefault(str(account_id), {})
        if key not in counts and legacy in counts:
            counts[key] = int(counts[legacy])
            changed = True
        if key not in limits and legacy in limits:
            limits[key] = int(limits[legacy])
            changed = True
        if changed:
            self._save()
        return key

    def _limit_for_today(self, account_id: str, today: str) -> int:
        account_limits = self.state.daily_limits.setdefault(account_id, {})
        if today not in account_limits:
            account_limits[today] = random.randint(self.daily_min, self.daily_max)
            self._save()
        return account_limits[today]

    def current_daily_limit(self, account_id: str, bucket_key: Optional[str] = None, now: Optional[datetime] = None) -> int:
        key = bucket_key or self._daily_key(account_id, now)
        return self._limit_for_today(account_id, key)

    def _used_today(self, account_id: str, today: str) -> int:
        return self.state.daily_counts.get(account_id, {}).get(today, 0)

    def _record_success(self, operation: Operation, today: str) -> None:
        counts = self.state.daily_counts.setdefault(operation.account_id, {})
        counts[today] = counts.get(today, 0) + 1
        delay = random.uniform(self.delay_min_seconds, self.delay_max_seconds)
        self.state.next_ready_at[operation.account_id] = time.time() + delay

    def account_eta(self, account_id: str) -> float:
        return max(0.0, self.state.next_ready_at.get(account_id, 0.0) - time.time())

    def _pending_remaining(self) -> bool:
        if any(
            op.status in {OperationStatus.PENDING, OperationStatus.FAILED}
            and op.attempts < self.max_attempts
            for op in self.state.operations
        ):
            return True
        return any(
            self._implicit_target_for(account_id) is not None
            for account_id in self.state.account_started_at
        )

    def add_targets(self, targets: Iterable[str]) -> int:
        added = 0
        for target in targets:
            target = str(target).strip()
            if target and target not in self.state.target_pool:
                self.state.target_pool.append(target)
                added += 1
        if added:
            self._save()
        return added

    def replace_targets(self, targets: Iterable[str]) -> dict[str, int]:
        """Replace the configured target pool and prune obsolete unfinished work.

        Successful history is retained for audit purposes. A currently RUNNING
        operation is also retained so changing Settings cannot invalidate an
        operation that has already been handed to the Telegram executor.
        """
        normalized = list(dict.fromkeys(
            str(target).strip() for target in targets if str(target).strip()
        ))
        old_targets = set(self.state.target_pool)
        new_targets = set(normalized)
        removed_targets = old_targets - new_targets
        removed_operations = 0
        if removed_targets:
            kept = []
            for op in self.state.operations:
                if (
                    op.contact_id in removed_targets
                    and op.status in {OperationStatus.PENDING, OperationStatus.FAILED, OperationStatus.PAUSED}
                ):
                    removed_operations += 1
                    continue
                kept.append(op)
            self.state.operations = kept
        changed = normalized != self.state.target_pool or removed_operations > 0
        self.state.target_pool = normalized
        if changed:
            self._rebuild_operation_indexes()
            self._save()
        return {
            "targets": len(normalized),
            "added_targets": len(new_targets - old_targets),
            "removed_targets": len(removed_targets),
            "removed_operations": removed_operations,
        }

    def sync_targets_to_accounts(
        self,
        account_ids: Iterable[str],
        *,
        allowed: Optional[Callable[[str, str], bool]] = None,
        prune_disallowed: bool = False,
    ) -> int:
        """Synchronize the saved target pool to accounts.

        ``allowed`` can enforce host-level routing rules (for example GEO
        matching) without putting account metadata into the queue state.
        When ``prune_disallowed`` is true, not-yet-completed operations that no
        longer satisfy the routing rule are removed; successful history is kept.
        """
        accounts = list(dict.fromkeys(str(x).strip() for x in account_ids if str(x).strip()))
        account_set = set(accounts)
        self._lazy_allowed = allowed
        changed = False
        if allowed is not None and prune_disallowed:
            kept = []
            for op in self.state.operations:
                if (
                    op.account_id in account_set
                    and op.status in {OperationStatus.PENDING, OperationStatus.FAILED, OperationStatus.PAUSED}
                    and not allowed(op.account_id, op.contact_id)
                ):
                    changed = True
                    continue
                kept.append(op)
            self.state.operations = kept

        # Pending account→target pairs are implicit. Materialising the entire
        # Cartesian product is prohibitively expensive for large pools
        # (500 accounts would create 249,500 JSON records before doing any work).
        # We only persist a pair after it is actually selected/attempted.
        if changed:
            self._rebuild_operation_indexes()
            self._save()
        return 0

    def build_full_mesh(self, account_ids: Iterable[str]) -> int:
        accounts = list(dict.fromkeys(str(x).strip() for x in account_ids if str(x).strip()))
        existing = {(op.account_id, op.contact_id) for op in self.state.operations}
        added = 0
        for account_id in accounts:
            for contact_id in accounts:
                if account_id == contact_id or (account_id, contact_id) in existing:
                    continue
                self.state.operations.append(Operation(operation_id=f"{account_id}->{contact_id}", account_id=account_id, contact_id=contact_id))
                existing.add((account_id, contact_id))
                added += 1
        if added:
            self._rebuild_operation_indexes()
            self._save()
        return added

    def _implicit_target_for(self, account_id: str) -> Optional[str]:
        account_id = str(account_id)
        for target in self.state.target_pool:
            target = str(target)
            if not target or target == account_id:
                continue
            if self._lazy_allowed is not None and not self._lazy_allowed(account_id, target):
                continue
            if (account_id, target) in self._operation_by_pair:
                continue
            return target
        return None

    def _implicit_pending_count(self, account_id: str) -> int:
        account_id = str(account_id)
        return sum(
            1 for target in self.state.target_pool
            if str(target) and str(target) != account_id
            and (self._lazy_allowed is None or self._lazy_allowed(account_id, str(target)))
            and (account_id, str(target)) not in self._operation_by_pair
        )

    def operation_for(self, account_id: str, contact_id: str) -> Optional[Operation]:
        account_id = str(account_id)
        contact_id = str(contact_id)
        return self._operation_by_pair.get((account_id, contact_id))

    def record_reciprocal_success(self, account_id: str, contact_id: str) -> bool:
        """Mark the reverse half of a mutual contact pair as completed.

        The physical Telegram action is performed by the host. This method only
        updates queue history, the counterpart's own 24-hour quota and timer.
        It is idempotent: an already successful reverse operation is not counted
        twice.
        """
        account_id = str(account_id)
        contact_id = str(contact_id)
        operation = self.operation_for(account_id, contact_id)
        if operation is None:
            operation = Operation(
                operation_id=f"{account_id}->{contact_id}",
                account_id=account_id,
                contact_id=contact_id,
            )
            self.state.operations.append(operation)
            self._index_operation(operation)
        if operation.status == OperationStatus.SUCCESS:
            return False
        today = self._daily_key(account_id)
        operation.status = OperationStatus.SUCCESS
        operation.attempts = max(1, int(operation.attempts or 0))
        operation.error = None
        operation.updated_at = time.time()
        self._record_success(operation, today)
        self._save()
        return True

    def pending_for(self, account_id: str) -> list[Operation]:
        return [
            op for op in self._operations_by_account.get(str(account_id), [])
            if op.status in {OperationStatus.PENDING, OperationStatus.RUNNING, OperationStatus.FAILED}
        ]

    def status(self) -> dict[str, int | bool | str | None]:
        counts = {status.value: 0 for status in OperationStatus}
        for op in self.state.operations:
            counts[op.status.value] += 1
        implicit = sum(
            self._implicit_pending_count(account_id)
            for account_id in self.state.account_started_at
        )
        counts[OperationStatus.PENDING.value] += implicit
        return {
            **counts,
            "total": len(self.state.operations) + implicit,
            "materialized": len(self.state.operations),
            "paused": self.state.paused,
            "pause_reason": self.state.pause_reason,
        }

    def account_status(self, account_id: str, now: Optional[datetime] = None) -> dict[str, object]:
        current = now or datetime.now()
        bucket = self._daily_key(account_id, current)
        limit = self.current_daily_limit(account_id, bucket)
        used = self._used_today(account_id, bucket)
        return {
            "day": self.account_day(account_id, current),
            "limit": limit,
            "used": used,
            "remaining": max(0, limit - used),
            "eta_seconds": self.account_eta(account_id),
            "pending": (
                sum(1 for op in self.pending_for(account_id) if op.status in {OperationStatus.PENDING, OperationStatus.FAILED})
                + self._implicit_pending_count(account_id)
            ),
        }

    def next_pending_operation(self, account_id: str) -> Optional[Operation]:
        account_id = str(account_id)
        existing = next((
            op for op in self._operations_by_account.get(account_id, [])
            if op.status in {OperationStatus.PENDING, OperationStatus.FAILED}
            and op.attempts < self.max_attempts
        ), None)
        if existing is not None:
            return existing
        target = self._implicit_target_for(account_id)
        if target is None:
            return None
        operation = Operation(
            operation_id=f"{account_id}->{target}",
            account_id=account_id,
            contact_id=target,
        )
        self.state.operations.append(operation)
        self._index_operation(operation)
        # Do not write here: merely asking the scheduler for the next pair must
        # not cause one disk write per account. The operation is persisted when
        # execution actually starts or its state changes.
        return operation

    def account_daily_remaining(self, account_id: str, bucket_key: Optional[str] = None, now: Optional[datetime] = None) -> int:
        key = bucket_key or self._daily_key(account_id, now)
        limit = self.current_daily_limit(account_id, key)
        return max(0, limit - self._used_today(account_id, key))

    def account_next_eligible_at(self, account_id: str, now: Optional[datetime] = None) -> datetime:
        current = now or datetime.now()
        key = self._daily_key(account_id, current)
        if self.account_daily_remaining(account_id, key) <= 0:
            boundary = next_day_boundary_epoch(
                self._started_epoch(account_id), now_epoch=current.timestamp()
            )
            return datetime.fromtimestamp(boundary)
        ready_epoch = float(self.state.next_ready_at.get(str(account_id), 0.0) or 0.0)
        if ready_epoch <= current.timestamp():
            return current
        return datetime.fromtimestamp(ready_epoch)

    async def run_one_for_account_async(self, account_id: str, execute, *, should_continue=None) -> dict[str, object]:
        """Execute at most one currently eligible operation for one account.

        Contact actions are intentionally serialized through one queue lock. A
        mutual A↔B operation updates both accounts, so serial execution prevents
        the reverse B→A scheduler task from racing the same pair.
        """
        import asyncio
        if self._run_lock is None:
            self._run_lock = asyncio.Lock()
        async with self._run_lock:
            return await self._run_one_for_account_unlocked(
                account_id, execute, should_continue=should_continue
            )

    async def _run_one_for_account_unlocked(self, account_id: str, execute, *, should_continue=None) -> dict[str, object]:
        import asyncio
        account_id = str(account_id)
        if self.state.paused:
            return {"result": "paused", "operation": None, **self.account_status(account_id)}
        today = self._daily_key(account_id)
        if self._used_today(account_id, today) >= self._limit_for_today(account_id, today):
            return {"result": "daily_limit", "operation": None, **self.account_status(account_id)}
        if self.account_eta(account_id) > 0:
            return {"result": "timer", "operation": None, **self.account_status(account_id)}
        operation = self.next_pending_operation(account_id)
        if operation is None:
            return {"result": "empty", "operation": None, **self.account_status(account_id)}
        if should_continue and not should_continue(operation):
            return {"result": "stopped", "operation": operation.operation_id, **self.account_status(account_id)}

        operation.status = OperationStatus.RUNNING
        operation.attempts += 1
        operation.error = None
        operation.updated_at = time.time()
        self._save()
        try:
            succeeded = await execute(operation.account_id, operation.contact_id)
            if not succeeded:
                raise RuntimeError("executor returned failure")
        except asyncio.CancelledError:
            operation.status = OperationStatus.PENDING
            operation.error = "operation cancelled"
            operation.updated_at = time.time()
            self._save()
            raise
        except DeferredOperation as error:
            operation.status = OperationStatus.PENDING
            operation.attempts = max(0, operation.attempts - 1)
            operation.error = str(error)
            operation.updated_at = time.time()
            self._save()
            return {
                "result": "deferred", "operation": operation.operation_id,
                "error": str(error), "retry_at": error.retry_at,
                **self.account_status(account_id),
            }
        except Exception as error:
            operation.status = OperationStatus.FAILED
            operation.error = str(error)
            operation.updated_at = time.time()
            self._save()
            if _looks_like_stop_condition(error):
                self.pause(f"stopped after host error: {error}")
            return {
                "result": "failed", "operation": operation.operation_id,
                "error": str(error), **self.account_status(account_id),
            }
        operation.status = OperationStatus.SUCCESS
        operation.updated_at = time.time()
        self._record_success(operation, today)
        self._save()
        return {"result": "success", "operation": operation.operation_id, **self.account_status(account_id)}

    def pause(self, reason: str = "paused by operator") -> None:
        self.state.paused = True
        self.state.pause_reason = reason
        self._save()

    def resume(self) -> None:
        self.state.paused = False
        self.state.pause_reason = None
        for op in self.state.operations:
            if op.status == OperationStatus.RUNNING:
                op.status = OperationStatus.PENDING
                op.updated_at = time.time()
        self._save()

    async def run_async(
        self,
        execute,
        *,
        should_continue=None,
        account_allowed: Optional[Callable[[str], bool]] = None,
        wait_for_next_day: bool = False,
    ):
        import asyncio
        if self.state.paused:
            return self.status()
        while True:
            made_progress = False
            # Fairness: make one eligible operation per account per pass. Each
            # account has its own exact 24-hour quota boundary.
            account_ids = list(self.state.account_started_at)
            for account_id in account_ids:
                if self.state.paused:
                    break
                if account_allowed is not None and not account_allowed(account_id):
                    continue
                today = self._daily_key(account_id)
                limit = self._limit_for_today(account_id, today)
                if self._used_today(account_id, today) >= limit:
                    continue
                remaining = self.account_eta(account_id)
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 1.0))
                    continue
                operation = self.next_pending_operation(account_id)
                if operation is None:
                    continue
                if should_continue and not should_continue(operation):
                    self.pause("operator stopped the queue")
                    break
                operation.status = OperationStatus.RUNNING
                operation.attempts += 1
                operation.error = None
                operation.updated_at = time.time()
                self._save()
                try:
                    succeeded = await execute(operation.account_id, operation.contact_id)
                    if not succeeded:
                        raise RuntimeError("executor returned failure")
                except asyncio.CancelledError:
                    operation.status = OperationStatus.PENDING
                    operation.error = "operation cancelled"
                    operation.updated_at = time.time()
                    self._save()
                    raise
                except DeferredOperation as error:
                    operation.status = OperationStatus.PENDING
                    operation.attempts = max(0, operation.attempts - 1)
                    operation.error = str(error)
                    operation.updated_at = time.time()
                    self._save()
                    continue
                except Exception as error:
                    operation.status = OperationStatus.FAILED
                    operation.error = str(error)
                    operation.updated_at = time.time()
                    self._save()
                    if _looks_like_stop_condition(error):
                        self.pause(f"stopped after host error: {error}")
                        break
                else:
                    operation.status = OperationStatus.SUCCESS
                    operation.updated_at = time.time()
                    self._record_success(operation, today)
                    self._save()
                    made_progress = True
            if self.state.paused or not wait_for_next_day or not self._pending_remaining():
                break
            if not made_progress:
                await asyncio.sleep(1.0)
        return self.status()


def _looks_like_stop_condition(error: Exception) -> bool:
    message = str(error).lower()
    stop_markers = (
        "floodwait", "flood wait", "too many requests", "rate limit",
        "unauthorized", "session revoked", "session invalid", "authorization key invalid",
    )
    return any(marker in message for marker in stop_markers)
