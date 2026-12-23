"""Persistent queue for Autopilot group-join tasks.

The queue stores only public usernames/invite hashes, scheduling metadata and
results. Telegram clients/credentials stay in the host application.
"""
from __future__ import annotations

import json
import random
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import parse_qs, urlparse

from tam.domain.age import day_number as real_day_number, next_day_boundary_epoch, parse_anchor_epoch

_PUBLIC_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")
_INVITE_RE = re.compile(r"^[A-Za-z0-9_-]{5,}$")
_RESERVED = {"joinchat", "addlist", "share", "addstickers", "proxy", "s"}


def normalize_group_target(value: object) -> dict[str, str] | None:
    """Normalize @username / t.me/name / t.me/+hash / t.me/joinchat/hash / tg://join."""
    raw = str(value or "").strip()
    if not raw:
        return None
    raw = raw.strip("<>[](){}\"'")

    if raw.startswith("@"):  # public username
        username = raw[1:].strip()
        if _PUBLIC_RE.fullmatch(username) and username.lower() not in _RESERVED:
            username = username.lower()
            return {"key": f"public:{username}", "kind": "public", "value": username, "display": f"https://t.me/{username}"}
        return None

    lower = raw.lower()
    if lower.startswith("tg://join"):
        try:
            invite = parse_qs(urlparse(raw).query).get("invite", [""])[0].strip()
        except Exception:
            invite = ""
        if _INVITE_RE.fullmatch(invite):
            return {"key": f"invite:{invite}", "kind": "invite", "value": invite, "display": f"https://t.me/+{invite}"}
        return None

    candidate = raw
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
        if candidate.lower().startswith(("t.me/", "telegram.me/", "www.t.me/")):
            candidate = "https://" + candidate
    try:
        parsed = urlparse(candidate)
    except Exception:
        parsed = None
    if parsed and parsed.netloc.lower().removeprefix("www.") in {"t.me", "telegram.me"}:
        path = parsed.path.strip("/")
        if path.startswith("+"):
            invite = path[1:].split("/", 1)[0].strip()
            if _INVITE_RE.fullmatch(invite):
                return {"key": f"invite:{invite}", "kind": "invite", "value": invite, "display": f"https://t.me/+{invite}"}
            return None
        if path.lower().startswith("joinchat/"):
            invite = path.split("/", 1)[1].split("/", 1)[0].strip()
            if _INVITE_RE.fullmatch(invite):
                return {"key": f"invite:{invite}", "kind": "invite", "value": invite, "display": f"https://t.me/+{invite}"}
            return None
        if path.lower().startswith("s/"):
            path = path.split("/", 1)[1]
        username = path.split("/", 1)[0].strip().lstrip("@")
        if _PUBLIC_RE.fullmatch(username) and username.lower() not in _RESERVED:
            username = username.lower()
            return {"key": f"public:{username}", "kind": "public", "value": username, "display": f"https://t.me/{username}"}
        return None

    # Plain username without @ is accepted only when it unambiguously looks like one.
    if _PUBLIC_RE.fullmatch(raw) and raw.lower() not in _RESERVED:
        username = raw.lower()
        return {"key": f"public:{username}", "kind": "public", "value": username, "display": f"https://t.me/{username}"}
    return None


class GroupJoinQueue:
    """Persistent group target allocator with per-account daily quotas and timers."""

    AUTO_TARGET_LIMIT = 200

    def __init__(self, state_path: str | Path, **settings) -> None:
        self.state_path = Path(state_path)
        self._lock = threading.RLock()
        self.state = self._load()
        self.configure(**settings)

    @staticmethod
    def _empty_state() -> dict:
        return {
            "targets": [],
            "auto_targets": [],
            "target_meta": {},
            "disabled_targets": {},
            "pair_state": {},
            "memberships": {},
            "active_accounts": [],
            "account_started_at": {},
            "daily_success": {},
            "daily_attempts": {},
            "daily_limits": {},
            "next_ready_at": {},
            "global_next_ready_at": 0.0,
            "account_disabled": {},
            "previewed": {},
            "read_daily_success": {},
            "read_daily_preview": {},
            "read_daily_limits": {},
            "read_next_ready_at": {},
            "read_preview_next_ready_at": {},
            "read_global_next_ready_at": 0.0,
        }

    @property
    def _backup_path(self) -> Path:
        return self.state_path.with_suffix(self.state_path.suffix + ".bak")

    @staticmethod
    def _read_raw(path: Path) -> dict:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("group queue state root must be an object")
        return raw

    def _load(self) -> dict:
        raw = None
        for candidate in (self.state_path, self._backup_path):
            if not candidate.exists():
                continue
            try:
                raw = self._read_raw(candidate)
                break
            except (OSError, json.JSONDecodeError, ValueError):
                continue
        state = self._empty_state()
        if isinstance(raw, dict):
            for key in state:
                if key in raw and isinstance(raw[key], type(state[key])):
                    state[key] = raw[key]
        return state

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        if self.state_path.exists():
            try:
                self._read_raw(self.state_path)
                self.state_path.replace(self._backup_path)
            except Exception:
                pass
        tmp.replace(self.state_path)

    def configure(
        self, *, daily_min=1, daily_max=3, delay_min_seconds=2700, delay_max_seconds=7200,
        max_attempts_per_day=5, max_accounts_per_group=3, global_delay_seconds=0,
        already_pause_seconds=0, request_pause_seconds=0, error_pause_seconds=60,
        approval_retry_seconds=21600, error_retry_seconds=1800, floodwait_extra_seconds=0,
    ) -> None:
        values = {
            "daily_min": int(daily_min), "daily_max": int(daily_max),
            "delay_min_seconds": float(delay_min_seconds), "delay_max_seconds": float(delay_max_seconds),
            "max_attempts_per_day": int(max_attempts_per_day),
            "max_accounts_per_group": int(max_accounts_per_group),
            "global_delay_seconds": float(global_delay_seconds), "already_pause_seconds": float(already_pause_seconds),
            "request_pause_seconds": float(request_pause_seconds), "error_pause_seconds": float(error_pause_seconds),
            "approval_retry_seconds": float(approval_retry_seconds), "error_retry_seconds": float(error_retry_seconds),
            "floodwait_extra_seconds": float(floodwait_extra_seconds),
        }
        for key, value in values.items():
            if value < 0:
                raise ValueError(f"{key} cannot be negative")
        if values["daily_max"] < values["daily_min"]:
            raise ValueError("daily_max cannot be less than daily_min")
        if values["delay_max_seconds"] < values["delay_min_seconds"]:
            raise ValueError("delay_max_seconds cannot be less than delay_min_seconds")
        for key, value in values.items():
            setattr(self, key, value)

    def replace_targets(self, values: Iterable[object]) -> tuple[list[str], list[str]]:
        normalized: list[dict[str, str]] = []
        invalid: list[str] = []
        seen = set()
        for raw in values:
            text = str(raw or "").strip()
            if not text:
                continue
            item = normalize_group_target(text)
            if item is None:
                invalid.append(text)
                continue
            if item["key"] in seen:
                continue
            seen.add(item["key"])
            normalized.append(item)
        with self._lock:
            new_targets = [item["key"] for item in normalized]
            old_targets = list(self.state.setdefault("targets", []))
            meta = self.state.setdefault("target_meta", {})
            changed = old_targets != new_targets
            self.state["targets"] = new_targets
            # A manually added link wins over the same auto-discovered one.
            auto_targets = [key for key in self.state.setdefault("auto_targets", []) if key not in set(new_targets)]
            if auto_targets != self.state["auto_targets"]:
                self.state["auto_targets"] = auto_targets
                changed = True
            for item in normalized:
                desired = {"kind": item["kind"], "value": item["value"], "display": item["display"]}
                if meta.get(item["key"]) != desired:
                    meta[item["key"]] = desired
                    changed = True
            if changed:
                self._save()
        return [item["display"] for item in normalized], invalid

    def target_pool(self) -> list[str]:
        """Manual + auto-discovered targets, de-duplicated, manual first."""
        with self._lock:
            result = []
            seen = set()
            for key in list(self.state.get("targets", [])) + list(self.state.get("auto_targets", [])):
                key = str(key or "")
                if key and key not in seen:
                    seen.add(key)
                    result.append(key)
            return result

    def auto_target_inputs(self) -> list[str]:
        with self._lock:
            meta = self.state.get("target_meta", {})
            return [
                str(meta.get(key, {}).get("display") or key)
                for key in self.state.get("auto_targets", [])
            ]

    def add_discovered_target(self, value: object, meta: Optional[dict] = None) -> str:
        """Register one group found by the app itself. Returns its key or "".

        Auto targets live in their own bucket so saving the manual list
        (replace_targets) never erases what the accounts discovered.
        """
        item = normalize_group_target(value)
        if item is None:
            return ""
        key = item["key"]
        with self._lock:
            auto = self.state.setdefault("auto_targets", [])
            if key in self.state.get("targets", []) or key in auto:
                return key
            if len(auto) >= self.AUTO_TARGET_LIMIT:
                # ponytail: O(n) eviction of the oldest auto target with no history;
                # fine at 200 entries, switch to a deque index if the cap grows.
                pairs = self.state.get("pair_state", {})
                busy = {
                    str(p.get("target_key"))
                    for p in pairs.values()
                    if isinstance(p, dict)
                    and p.get("status") in {"reserved", "running", "retry", "waiting_approval"}
                }
                removable = next(
                    (
                        old for old in auto
                        if not self.state.get("memberships", {}).get(old) and old not in busy
                    ),
                    None,
                )
                if removable is None:
                    return ""
                auto.remove(removable)
            auto.append(key)
            meta_map = self.state.setdefault("target_meta", {})
            desired = dict(meta_map.get(key, {}))
            desired.update({"kind": item["kind"], "value": item["value"], "display": item["display"]})
            for extra_key, extra_value in dict(meta or {}).items():
                if extra_value not in (None, ""):
                    desired[str(extra_key)] = extra_value
            meta_map[key] = desired
            self._save()
        return key

    def target_inputs(self) -> list[str]:
        with self._lock:
            result = []
            meta = self.state.get("target_meta", {})
            for key in self.state.get("targets", []):
                item = meta.get(key, {})
                result.append(str(item.get("display") or key))
            return result

    def register_accounts(self, account_ids: Iterable[str], started_at: Optional[dict[str, object]] = None) -> None:
        started_at = started_at or {}
        changed = False
        with self._lock:
            mapping = self.state.setdefault("account_started_at", {})
            for account_id in dict.fromkeys(str(x).strip() for x in account_ids if str(x).strip()):
                raw = started_at.get(account_id)
                epoch = parse_anchor_epoch(raw)
                text = datetime.fromtimestamp(epoch).isoformat(timespec="seconds")
                if mapping.get(account_id) != text:
                    mapping[account_id] = text
                    changed = True
            if changed:
                self._save()

    def set_active_accounts(self, account_ids: Iterable[str], started_at: Optional[dict[str, object]] = None) -> None:
        """Replace the current active pool while preserving historical memberships.

        Memberships of accounts that leave the active pool remain in history, but
        they no longer count as active occupants/claims for group allocation.
        """
        ids = list(dict.fromkeys(str(x).strip() for x in account_ids if str(x).strip()))
        self.register_accounts(ids, started_at or {})
        with self._lock:
            if self.state.setdefault("active_accounts", []) != ids:
                self.state["active_accounts"] = ids
                self._save()

    def active_account_ids(self) -> set[str]:
        with self._lock:
            return set(str(x) for x in self.state.setdefault("active_accounts", []) if str(x))

    def _started_epoch(self, account_id: str) -> float:
        raw = self.state.setdefault("account_started_at", {}).get(str(account_id))
        if not raw:
            self.register_accounts([account_id])
            raw = self.state["account_started_at"][str(account_id)]
        return parse_anchor_epoch(raw)

    def _day_key(self, account_id: str, now: Optional[datetime] = None) -> str:
        current = now or datetime.now()
        day = real_day_number(self._started_epoch(str(account_id)), now_epoch=current.timestamp())
        return f"age-day-{day:06d}"

    def _daily_limit(self, account_id: str, day_key: str) -> int:
        limits = self.state.setdefault("daily_limits", {}).setdefault(str(account_id), {})
        if day_key not in limits:
            limits[day_key] = random.randint(self.daily_min, self.daily_max)
            self._save()
        return int(limits[day_key])

    def daily_remaining(self, account_id: str, now: Optional[datetime] = None) -> int:
        with self._lock:
            day = self._day_key(account_id, now)
            limit = self._daily_limit(str(account_id), day)
            used = int(self.state.setdefault("daily_success", {}).setdefault(str(account_id), {}).get(day, 0) or 0)
            return max(0, limit - used)

    def attempts_remaining(self, account_id: str, now: Optional[datetime] = None) -> int | None:
        if self.max_attempts_per_day == 0:
            return None
        with self._lock:
            day = self._day_key(account_id, now)
            used = int(self.state.setdefault("daily_attempts", {}).setdefault(str(account_id), {}).get(day, 0) or 0)
            return max(0, self.max_attempts_per_day - used)

    def account_disabled_reason(self, account_id: str) -> str:
        return str(self.state.setdefault("account_disabled", {}).get(str(account_id), "") or "")

    def disable_account(self, account_id: str, reason: str) -> None:
        with self._lock:
            self.state.setdefault("account_disabled", {})[str(account_id)] = str(reason)[:500]
            self._save()

    def enable_account(self, account_id: str) -> None:
        with self._lock:
            if self.state.setdefault("account_disabled", {}).pop(str(account_id), None) is not None:
                self._save()

    def _pair_key(self, account_id: str, target_key: str) -> str:
        return f"{account_id}::{target_key}"

    def _active_claim_count(self, target_key: str) -> int:
        active = set(str(x) for x in self.state.setdefault("active_accounts", []) if str(x))
        members = {
            str(x) for x in self.state.setdefault("memberships", {}).get(target_key, [])
            if str(x) in active
        }
        pending = set()
        for pair in self.state.setdefault("pair_state", {}).values():
            if not isinstance(pair, dict) or str(pair.get("target_key")) != target_key:
                continue
            aid = str(pair.get("account_id", ""))
            if aid in active and pair.get("status") in {"reserved", "running", "retry", "waiting_approval"}:
                pending.add(aid)
        return len(members | pending)

    def _target_available_for(self, account_id: str, target_key: str, now_epoch: float) -> bool:
        aid = str(account_id)
        active = set(str(x) for x in self.state.setdefault("active_accounts", []) if str(x))
        if aid not in active:
            return False
        if target_key in self.state.setdefault("disabled_targets", {}):
            return False
        members = set(str(x) for x in self.state.setdefault("memberships", {}).get(target_key, []))
        if aid in members:
            return False
        pair = self.state.setdefault("pair_state", {}).get(self._pair_key(account_id, target_key), {})
        status = str(pair.get("status", ""))
        if status in {"joined", "already", "failed_permanent"}:
            return False
        if status == "preview":
            day = self._day_key(account_id, datetime.fromtimestamp(now_epoch))
            if str(pair.get("preview_day", "")) == day:
                return False
        # 15.47: configurable cap, calculated ONLY from the CURRENT active pool.
        # 0 means unlimited. Historical memberships from removed/inactive accounts
        # do not occupy a slot, so a new active account can replace them.
        if self.max_accounts_per_group > 0:
            if self._active_claim_count(target_key) >= self.max_accounts_per_group:
                return False
        return True

    def assignment_for_account(self, account_id: str) -> dict | None:
        aid = str(account_id)
        with self._lock:
            for pair in self.state.setdefault("pair_state", {}).values():
                if not isinstance(pair, dict) or str(pair.get("account_id")) != aid:
                    continue
                if pair.get("status") in {"reserved", "running", "retry", "waiting_approval"}:
                    return dict(pair)
        return None

    def ensure_assignment(self, account_id: str, now: Optional[datetime] = None) -> dict | None:
        aid = str(account_id)
        current = now or datetime.now()
        now_epoch = current.timestamp()
        with self._lock:
            if aid not in set(str(x) for x in self.state.setdefault("active_accounts", []) if str(x)):
                return None
            existing = self.assignment_for_account(aid)
            if existing is not None:
                return existing
            if self.account_disabled_reason(aid):
                return None
            if self.daily_remaining(aid, current) <= 0:
                return None
            remaining_attempts = self.attempts_remaining(aid, current)
            if remaining_attempts is not None and remaining_attempts <= 0:
                return None
            targets = self.target_pool()
            if not targets:
                return None
            # Rotate start point by account/day so large fleets do not all prefer the same first link.
            seed = hash((aid, self._day_key(aid, current)))
            start = abs(seed) % len(targets)
            ordered = targets[start:] + targets[:start]
            for target_key in ordered:
                if not self._target_available_for(aid, target_key, now_epoch):
                    continue
                meta = dict(self.state.setdefault("target_meta", {}).get(target_key, {}))
                pair = {
                    "account_id": aid,
                    "target_key": target_key,
                    "kind": str(meta.get("kind", "")),
                    "value": str(meta.get("value", "")),
                    "display": str(meta.get("display", target_key)),
                    "status": "reserved",
                    "attempts": 0,
                    "retry_at": 0.0,
                    "updated_at": now_epoch,
                    "last_error": "",
                }
                self.state.setdefault("pair_state", {})[self._pair_key(aid, target_key)] = pair
                self._save()
                return dict(pair)
        return None

    def account_next_eligible_at(self, account_id: str, now: Optional[datetime] = None) -> datetime:
        aid = str(account_id)
        current = now or datetime.now()
        with self._lock:
            timestamps = [current.timestamp(), float(self.state.setdefault("next_ready_at", {}).get(aid, 0) or 0)]
            assignment = self.assignment_for_account(aid)
            if assignment is not None:
                timestamps.append(float(assignment.get("retry_at", 0) or 0))
            if self.daily_remaining(aid, current) <= 0:
                timestamps.append(next_day_boundary_epoch(self._started_epoch(aid), now_epoch=current.timestamp()))
            rem = self.attempts_remaining(aid, current)
            if rem is not None and rem <= 0:
                timestamps.append(next_day_boundary_epoch(self._started_epoch(aid), now_epoch=current.timestamp()))
            return datetime.fromtimestamp(max(timestamps))

    def global_ready_at(self) -> float:
        return float(self.state.get("global_next_ready_at", 0) or 0)

    def mark_global_request(self, when: Optional[float] = None) -> None:
        with self._lock:
            base = float(when if when is not None else time.time())
            self.state["global_next_ready_at"] = base + self.global_delay_seconds
            self._save()

    def mark_attempt(self, account_id: str, target_key: str, now: Optional[datetime] = None) -> None:
        aid, key = str(account_id), str(target_key)
        current = now or datetime.now()
        with self._lock:
            day = self._day_key(aid, current)
            attempts = self.state.setdefault("daily_attempts", {}).setdefault(aid, {})
            attempts[day] = int(attempts.get(day, 0) or 0) + 1
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair["status"] = "running"
            pair["attempts"] = int(pair.get("attempts", 0) or 0) + 1
            pair["updated_at"] = current.timestamp()
            self._save()

    def _set_account_pause(self, account_id: str, seconds: float, now_epoch: float) -> None:
        aid = str(account_id)
        self.state.setdefault("next_ready_at", {})[aid] = max(
            float(self.state.setdefault("next_ready_at", {}).get(aid, 0) or 0),
            now_epoch + max(0.0, float(seconds)),
        )

    def _add_membership(self, account_id: str, target_key: str) -> None:
        members = self.state.setdefault("memberships", {}).setdefault(str(target_key), [])
        aid = str(account_id)
        if aid not in members:
            members.append(aid)

    def record_joined(self, account_id: str, target_key: str, *, already=False, telegram_id="", now=None) -> None:
        aid, key = str(account_id), str(target_key)
        current = now or datetime.now(); epoch = current.timestamp()
        with self._lock:
            self._add_membership(aid, key)
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair.update({"status": "already" if already else "joined", "retry_at": 0.0, "updated_at": epoch, "last_error": ""})
            if telegram_id:
                pair["telegram_id"] = str(telegram_id)
                self.state.setdefault("target_meta", {}).setdefault(key, {})["telegram_id"] = str(telegram_id)
            if already:
                pause = self.already_pause_seconds
            else:
                day = self._day_key(aid, current)
                counts = self.state.setdefault("daily_success", {}).setdefault(aid, {})
                counts[day] = int(counts.get(day, 0) or 0) + 1
                pause = random.uniform(self.delay_min_seconds, self.delay_max_seconds)
            self._set_account_pause(aid, pause, epoch)
            self._save()

    def record_waiting_approval(self, account_id: str, target_key: str, now=None) -> None:
        aid, key = str(account_id), str(target_key)
        epoch = (now or datetime.now()).timestamp()
        with self._lock:
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair.update({"status": "waiting_approval", "retry_at": epoch + self.approval_retry_seconds, "updated_at": epoch, "last_error": "approval pending"})
            self._set_account_pause(aid, self.request_pause_seconds, epoch)
            self._save()

    def record_retry(self, account_id: str, target_key: str, error: str, *, retry_seconds: Optional[float] = None, now=None) -> None:
        aid, key = str(account_id), str(target_key)
        epoch = (now or datetime.now()).timestamp()
        delay = self.error_retry_seconds if retry_seconds is None else max(0.0, float(retry_seconds))
        with self._lock:
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair.update({"status": "retry", "retry_at": epoch + delay, "updated_at": epoch, "last_error": str(error)[:500]})
            self._set_account_pause(aid, self.error_pause_seconds, epoch)
            self._save()

    def record_permanent_failure(self, account_id: str, target_key: str, error: str, *, disable_target=False, now=None) -> None:
        aid, key = str(account_id), str(target_key)
        epoch = (now or datetime.now()).timestamp()
        with self._lock:
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair.update({"status": "failed_permanent", "retry_at": 0.0, "updated_at": epoch, "last_error": str(error)[:500]})
            if disable_target:
                self.state.setdefault("disabled_targets", {})[key] = str(error)[:500]
            self._set_account_pause(aid, self.error_pause_seconds, epoch)
            self._save()

    def record_preview(self, account_id: str, target_key: str, now=None) -> None:
        aid, key = str(account_id), str(target_key)
        current = now or datetime.now(); epoch = current.timestamp()
        with self._lock:
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair.update({"status": "preview", "retry_at": 0.0, "updated_at": epoch, "preview_day": self._day_key(aid, current)})
            self._set_account_pause(aid, random.uniform(self.delay_min_seconds, self.delay_max_seconds), epoch)
            self._save()

    def membership_targets_for_account(self, account_id: str) -> list[dict]:
        """Return current configured targets where this account is a known member."""
        aid = str(account_id)
        with self._lock:
            target_order = self.target_pool()
            memberships = self.state.setdefault("memberships", {})
            meta_map = self.state.setdefault("target_meta", {})
            pairs = self.state.setdefault("pair_state", {})
            result = []
            for target_key in target_order:
                members = set(str(x) for x in memberships.get(target_key, []))
                if aid not in members:
                    continue
                meta = dict(meta_map.get(target_key, {}))
                pair = dict(pairs.get(self._pair_key(aid, target_key), {}))
                result.append({
                    "target_key": target_key,
                    "kind": str(meta.get("kind", "")),
                    "value": str(meta.get("value", "")),
                    "display": str(meta.get("display", target_key)),
                    "telegram_id": str(pair.get("telegram_id") or meta.get("telegram_id") or ""),
                    "joined_at": float(pair.get("updated_at", 0) or 0),
                    "read_last_at": float(pair.get("read_last_at", 0) or 0),
                    "read_preview_last_at": float(pair.get("read_preview_last_at", 0) or 0),
                    "read_retry_at": float(pair.get("read_retry_at", 0) or 0),
                    "read_no_new_until": float(pair.get("read_no_new_until", 0) or 0),
                    "read_last_probe_at": float(pair.get("read_last_probe_at", 0) or 0),
                    "read_no_new_skips": int(pair.get("read_no_new_skips", 0) or 0),
                    "read_last_count": int(pair.get("read_last_count", 0) or 0),
                    "read_last_message_id": str(pair.get("read_last_message_id", "") or ""),
                    "read_last_message_at": str(pair.get("read_last_message_at", "") or ""),
                    "read_ack_sent": bool(pair.get("read_ack_sent", False)),
                    "read_ack_message_id": str(pair.get("read_ack_message_id", "") or ""),
                    "read_ack_last_at": float(pair.get("read_ack_last_at", 0) or 0),
                    "read_last_unread_before": int(pair.get("read_last_unread_before", 0) or 0),
                    "read_last_selected_by_unread": bool(pair.get("read_last_selected_by_unread", False)),
                    "read_last_error": str(pair.get("read_last_error", "") or ""),
                })
            return result

    def _read_daily_limit(self, account_id: str, day_key: str, daily_min: int, daily_max: int) -> int:
        low = max(0, int(daily_min)); high = max(low, int(daily_max))
        limits = self.state.setdefault("read_daily_limits", {}).setdefault(str(account_id), {})
        if day_key not in limits:
            limits[day_key] = random.randint(low, high)
            self._save()
        return max(0, int(limits[day_key]))

    def read_daily_remaining(self, account_id: str, daily_min: int, daily_max: int, now: Optional[datetime] = None, *, preview=False) -> int:
        aid = str(account_id); current = now or datetime.now()
        with self._lock:
            day = self._day_key(aid, current)
            limit = self._read_daily_limit(aid, day, daily_min, daily_max)
            bucket_name = "read_daily_preview" if preview else "read_daily_success"
            used = int(self.state.setdefault(bucket_name, {}).setdefault(aid, {}).get(day, 0) or 0)
            return max(0, limit - used)

    def read_global_ready_at(self) -> float:
        return float(self.state.get("read_global_next_ready_at", 0) or 0)

    def mark_read_global_request(self, delay_seconds: float, when: Optional[float] = None) -> None:
        with self._lock:
            base = float(when if when is not None else time.time())
            self.state["read_global_next_ready_at"] = base + max(0.0, float(delay_seconds))
            self._save()

    def select_read_target(
        self, account_id: str, *, daily_min: int, daily_max: int,
        first_delay_seconds: float = 0, now: Optional[datetime] = None, preview=False,
    ) -> dict | None:
        aid = str(account_id); current = now or datetime.now(); now_epoch = current.timestamp()
        with self._lock:
            memberships = self.membership_targets_for_account(aid)
            if not memberships:
                return None
            remaining = self.read_daily_remaining(aid, daily_min, daily_max, current, preview=preview)
            if remaining <= 0:
                account_due = next_day_boundary_epoch(self._started_epoch(aid), now_epoch=now_epoch)
            else:
                next_map = "read_preview_next_ready_at" if preview else "read_next_ready_at"
                account_due = max(now_epoch, float(self.state.setdefault(next_map, {}).get(aid, 0) or 0))
            candidates = []
            for item in memberships:
                last_at = float(item.get("read_preview_last_at" if preview else "read_last_at", 0) or 0)
                first_due = 0.0
                if last_at <= 0:
                    first_due = float(item.get("joined_at", 0) or 0) + max(0.0, float(first_delay_seconds))
                retry_due = float(item.get("read_retry_at", 0) or 0)
                no_new_due = float(item.get("read_no_new_until", 0) or 0)
                due = max(account_due, first_due, retry_due, no_new_due, now_epoch if remaining > 0 else 0.0)
                candidates.append((due, last_at, str(item.get("target_key", "")), item))
            if not candidates:
                return None
            candidates.sort(key=lambda row: (row[0], row[1], row[2]))
            due, _last, _key, chosen = candidates[0]
            result = dict(chosen)
            result["not_before"] = float(due)
            result["daily_remaining"] = int(remaining)
            return result

    def record_read_success(
        self, account_id: str, target_key: str, *, message_count: int,
        last_message_id: object = "", last_message_at: object = "",
        read_ack_sent: bool = False, read_ack_message_id: object = "",
        unread_before: int = 0, selected_by_unread: bool = False,
        delay_min_seconds: float = 0, delay_max_seconds: float = 0,
        now: Optional[datetime] = None,
    ) -> None:
        aid, key = str(account_id), str(target_key)
        current = now or datetime.now(); epoch = current.timestamp()
        low = max(0.0, float(delay_min_seconds)); high = max(low, float(delay_max_seconds))
        with self._lock:
            day = self._day_key(aid, current)
            counts = self.state.setdefault("read_daily_success", {}).setdefault(aid, {})
            counts[day] = int(counts.get(day, 0) or 0) + 1
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair.update({
                "read_last_at": epoch,
                "read_last_count": max(0, int(message_count)),
                "read_last_message_id": str(last_message_id or ""),
                "read_last_message_at": str(last_message_at or ""),
                "read_ack_sent": bool(read_ack_sent),
                "read_ack_message_id": str(read_ack_message_id or "") if read_ack_sent else "",
                "read_ack_last_at": epoch if read_ack_sent else float(pair.get("read_ack_last_at", 0) or 0),
                "read_last_unread_before": max(0, int(unread_before)),
                "read_last_selected_by_unread": bool(selected_by_unread),
                "read_retry_at": 0.0,
                "read_no_new_until": 0.0,
                "read_last_error": "",
            })
            self.state.setdefault("read_next_ready_at", {})[aid] = epoch + random.uniform(low, high)
            self._save()

    def record_read_no_change(
        self, account_id: str, target_key: str, *, top_message_id: object = "",
        unread_before: int = 0, retry_seconds: float = 0,
        now: Optional[datetime] = None,
    ) -> None:
        """Record a lightweight no-new-message probe without consuming a daily visit."""
        aid, key = str(account_id), str(target_key)
        current = now or datetime.now()
        epoch = current.timestamp()
        with self._lock:
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair["read_last_probe_at"] = epoch
            pair["read_no_new_until"] = epoch + max(0.0, float(retry_seconds))
            pair["read_probe_top_message_id"] = str(top_message_id or "")
            pair["read_probe_unread_count"] = max(0, int(unread_before))
            pair["read_no_new_skips"] = int(pair.get("read_no_new_skips", 0) or 0) + 1
            pair["read_last_error"] = ""
            self.state["read_no_new_skips_total"] = int(
                self.state.get("read_no_new_skips_total", 0) or 0
            ) + 1
            self._save()

    def record_read_preview(
        self, account_id: str, target_key: str, *, delay_min_seconds: float = 0,
        delay_max_seconds: float = 0, now: Optional[datetime] = None,
    ) -> None:
        aid, key = str(account_id), str(target_key)
        current = now or datetime.now(); epoch = current.timestamp()
        low = max(0.0, float(delay_min_seconds)); high = max(low, float(delay_max_seconds))
        with self._lock:
            day = self._day_key(aid, current)
            counts = self.state.setdefault("read_daily_preview", {}).setdefault(aid, {})
            counts[day] = int(counts.get(day, 0) or 0) + 1
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair["read_preview_last_at"] = epoch
            self.state.setdefault("read_preview_next_ready_at", {})[aid] = epoch + random.uniform(low, high)
            self._save()

    def record_read_retry(self, account_id: str, target_key: str, error: str, retry_seconds: float, now: Optional[datetime] = None) -> None:
        aid, key = str(account_id), str(target_key)
        epoch = (now or datetime.now()).timestamp()
        with self._lock:
            pair = self.state.setdefault("pair_state", {}).setdefault(self._pair_key(aid, key), {})
            pair["read_retry_at"] = epoch + max(0.0, float(retry_seconds))
            pair["read_last_error"] = str(error)[:500]
            self._save()

    def read_summary(self) -> dict[str, int]:
        with self._lock:
            pairs = [p for p in self.state.setdefault("pair_state", {}).values() if isinstance(p, dict)]
            return {
                "memberships": sum(len(v) for v in self.state.setdefault("memberships", {}).values() if isinstance(v, list)),
                "read_pairs": sum(1 for p in pairs if float(p.get("read_last_at", 0) or 0) > 0),
                "read_ack_pairs": sum(1 for p in pairs if bool(p.get("read_ack_sent", False))),
                "read_no_new_skips": int(self.state.get("read_no_new_skips_total", 0) or 0),
                "read_errors": sum(1 for p in pairs if str(p.get("read_last_error", "") or "")),
            }

    def summary(self) -> dict[str, int]:
        with self._lock:
            pairs = list(self.state.setdefault("pair_state", {}).values())
            return {
                "active_pool": len(self.state.get("active_accounts", [])),
                "targets": len(self.state.get("targets", [])),
                "auto_targets": len(self.state.get("auto_targets", [])),
                "disabled": len(self.state.get("disabled_targets", {})),
                "joined": sum(1 for p in pairs if isinstance(p, dict) and p.get("status") == "joined"),
                "already": sum(1 for p in pairs if isinstance(p, dict) and p.get("status") == "already"),
                "waiting": sum(1 for p in pairs if isinstance(p, dict) and p.get("status") == "waiting_approval"),
                "retry": sum(1 for p in pairs if isinstance(p, dict) and p.get("status") == "retry"),
                "failed": sum(1 for p in pairs if isinstance(p, dict) and p.get("status") == "failed_permanent"),
            }
