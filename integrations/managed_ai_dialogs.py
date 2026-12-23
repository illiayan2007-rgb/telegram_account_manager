from __future__ import annotations

import json
import random
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple


class ManagedAIDialogState:
    """Persistent limits/state for managed AI↔AI dialogs.

    The state is intentionally separate from config.json. Daily counters are tied
    to each account's own 24-hour age cycle and survive application restarts.
    """

    SCHEMA_VERSION = 1

    def __init__(self, path: Path, *, daily_min: int = 30, daily_max: int = 40):
        self.path = Path(path)
        self.daily_min = max(1, int(daily_min))
        self.daily_max = max(self.daily_min, int(daily_max))
        self._lock = threading.RLock()
        self.state: Dict[str, Any] = {
            "schema_version": self.SCHEMA_VERSION,
            "accounts": {},
            "pairs": {},
        }
        self._load()
        self._expire_stale_active_pairs()

    @staticmethod
    def _account_id(account: dict) -> str:
        return str(account.get("session") or account.get("phone") or account.get("id") or "").strip()

    @staticmethod
    def _anchor_epoch(account: dict) -> float:
        for key in ("age_started_epoch", "created_epoch", "added_epoch"):
            try:
                value = float(account.get(key, 0) or 0)
                if value > 0:
                    return value
            except (TypeError, ValueError):
                pass
        # Fallback only for legacy rows. It keeps a stable epoch once first seen.
        return time.time()

    @classmethod
    def _cycle_index(cls, account: dict, now: Optional[float] = None) -> int:
        current = float(now if now is not None else time.time())
        anchor = cls._anchor_epoch(account)
        return max(0, int((current - anchor) // 86400))

    @staticmethod
    def _pair_key(account_a_id: str, account_b_id: str) -> str:
        a, b = sorted((str(account_a_id), str(account_b_id)))
        return f"{a}||{b}"

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.state["accounts"] = dict(raw.get("accounts") or {})
                self.state["pairs"] = dict(raw.get("pairs") or {})
        except Exception:
            # A damaged managed-dialog state must never block the main manager.
            self.state = {"schema_version": self.SCHEMA_VERSION, "accounts": {}, "pairs": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = dict(self.state)
        payload["schema_version"] = self.SCHEMA_VERSION
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _expire_stale_active_pairs(self, stale_seconds: int = 1800) -> None:
        now = time.time()
        changed = False
        with self._lock:
            for pair in self.state.get("pairs", {}).values():
                if pair.get("active") and now - float(pair.get("last_message_at", 0) or 0) > stale_seconds:
                    pair["active"] = False
                    pair["closed_reason"] = "stale_restart"
                    changed = True
            if changed:
                self._save()

    def configure(self, *, daily_min: int, daily_max: int) -> None:
        with self._lock:
            self.daily_min = max(1, int(daily_min))
            self.daily_max = max(self.daily_min, int(daily_max))

    def _account_bucket(self, account: dict, now: Optional[float] = None) -> dict:
        account_id = self._account_id(account)
        if not account_id:
            raise ValueError("Account has no stable session id")
        current = float(now if now is not None else time.time())
        cycle = self._cycle_index(account, current)
        accounts = self.state.setdefault("accounts", {})
        bucket = accounts.setdefault(account_id, {})
        if int(bucket.get("cycle", -1)) != cycle:
            bucket.clear()
            bucket.update({
                "cycle": cycle,
                "limit": random.randint(self.daily_min, self.daily_max),
                "used": 0,
                "started_at": current,
            })
            self._save()
        elif "limit" not in bucket:
            bucket["limit"] = random.randint(self.daily_min, self.daily_max)
            bucket.setdefault("used", 0)
            self._save()
        return bucket

    def account_status(self, account: dict, now: Optional[float] = None) -> dict:
        with self._lock:
            bucket = self._account_bucket(account, now)
            limit = int(bucket.get("limit", self.daily_min) or self.daily_min)
            used = int(bucket.get("used", 0) or 0)
            return {
                "cycle": int(bucket.get("cycle", 0) or 0),
                "limit": limit,
                "used": used,
                "remaining": max(0, limit - used),
            }

    def can_send(self, account: dict, now: Optional[float] = None) -> bool:
        return self.account_status(account, now)["remaining"] > 0

    def record_send(self, account: dict, now: Optional[float] = None) -> dict:
        with self._lock:
            bucket = self._account_bucket(account, now)
            bucket["used"] = int(bucket.get("used", 0) or 0) + 1
            bucket["last_sent_at"] = float(now if now is not None else time.time())
            self._save()
            return self.account_status(account, now)

    def pair_state(self, account_a: dict, account_b: dict) -> dict:
        a_id = self._account_id(account_a)
        b_id = self._account_id(account_b)
        key = self._pair_key(a_id, b_id)
        with self._lock:
            return dict(self.state.setdefault("pairs", {}).get(key) or {})

    def account_has_active_pair(self, account: dict) -> bool:
        account_id = self._account_id(account)
        with self._lock:
            for pair in self.state.setdefault("pairs", {}).values():
                if pair.get("active") and account_id in pair.get("accounts", []):
                    return True
        return False

    def can_begin_pair(self, account_a: dict, account_b: dict, now: Optional[float] = None) -> bool:
        current = float(now if now is not None else time.time())
        a_id = self._account_id(account_a)
        b_id = self._account_id(account_b)
        if not a_id or not b_id or a_id == b_id:
            return False
        if not self.can_send(account_a, current) or not self.can_send(account_b, current):
            return False
        if self.account_has_active_pair(account_a) or self.account_has_active_pair(account_b):
            return False
        pair = self.pair_state(account_a, account_b)
        if pair.get("active"):
            return False
        return float(pair.get("next_start_at", 0) or 0) <= current

    def begin_pair(self, account_a: dict, account_b: dict, *, max_turns: int, initiator_id: str, now: Optional[float] = None) -> dict:
        current = float(now if now is not None else time.time())
        a_id = self._account_id(account_a)
        b_id = self._account_id(account_b)
        key = self._pair_key(a_id, b_id)
        with self._lock:
            pair = self.state.setdefault("pairs", {}).setdefault(key, {})
            pair.update({
                "accounts": [a_id, b_id],
                "active": True,
                "turns": 0,
                "max_turns": max(2, int(max_turns)),
                "initiator_id": str(initiator_id),
                "started_at": current,
                "last_message_at": current,
                "closed_reason": "",
            })
            self._save()
            return dict(pair)

    def is_active_pair(self, account_a: dict, account_b: dict) -> bool:
        return bool(self.pair_state(account_a, account_b).get("active"))

    def pair_can_continue(self, sender: dict, receiver: dict, now: Optional[float] = None) -> bool:
        current = float(now if now is not None else time.time())
        pair = self.pair_state(sender, receiver)
        if not pair.get("active"):
            return False
        if int(pair.get("turns", 0) or 0) >= int(pair.get("max_turns", 0) or 0):
            return False
        return self.can_send(sender, current) and self.can_send(receiver, current)

    def record_pair_message(self, sender: dict, receiver: dict, now: Optional[float] = None) -> dict:
        current = float(now if now is not None else time.time())
        sender_id = self._account_id(sender)
        receiver_id = self._account_id(receiver)
        key = self._pair_key(sender_id, receiver_id)
        with self._lock:
            pair = self.state.setdefault("pairs", {}).setdefault(key, {
                "accounts": [sender_id, receiver_id], "active": True, "turns": 0, "max_turns": 2,
            })
            pair["turns"] = int(pair.get("turns", 0) or 0) + 1
            pair["last_message_at"] = current
            self.record_send(sender, current)
            self._save()
            return dict(pair)

    def finish_pair(self, account_a: dict, account_b: dict, *, reason: str, next_start_at: float = 0.0) -> None:
        a_id = self._account_id(account_a)
        b_id = self._account_id(account_b)
        key = self._pair_key(a_id, b_id)
        with self._lock:
            pair = self.state.setdefault("pairs", {}).setdefault(key, {"accounts": [a_id, b_id]})
            pair["active"] = False
            pair["closed_reason"] = str(reason)
            pair["closed_at"] = time.time()
            pair["next_start_at"] = float(next_start_at or 0.0)
            self._save()

    def active_pairs_count(self) -> int:
        with self._lock:
            return sum(1 for pair in self.state.setdefault("pairs", {}).values() if pair.get("active"))

    def finish_all_active(self, reason: str = "responder_stopped") -> int:
        changed = 0
        with self._lock:
            for pair in self.state.setdefault("pairs", {}).values():
                if pair.get("active"):
                    pair["active"] = False
                    pair["closed_reason"] = str(reason)
                    pair["closed_at"] = time.time()
                    pair["next_start_at"] = time.time()
                    changed += 1
            if changed:
                self._save()
        return changed

    def total_usage(self, accounts: Iterable[dict]) -> Tuple[int, int]:
        used = 0
        limit = 0
        for account in accounts:
            status = self.account_status(account)
            used += int(status["used"])
            limit += int(status["limit"])
        return used, limit
