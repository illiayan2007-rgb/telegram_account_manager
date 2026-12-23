from __future__ import annotations

import hashlib
from datetime import datetime, timezone


def _epoch(value) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        try:
            return float(value.timestamp())
        except (OSError, OverflowError, ValueError):
            return 0.0
    return 0.0


def _iso(value) -> str:
    if isinstance(value, datetime):
        try:
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.isoformat(timespec="seconds")
        except (ValueError, OSError, OverflowError):
            return ""
    return ""


def _fingerprint(auth) -> str:
    """Return a stable, non-reversible identifier for an authorization.

    The raw Telegram authorization hash is deliberately never persisted.
    """
    raw_hash = getattr(auth, "hash", None)
    if raw_hash is not None:
        raw = f"hash:{raw_hash}".encode("utf-8", "replace")
    else:
        raw = "|".join(
            str(getattr(auth, key, "") or "")
            for key in (
                "device_model", "platform", "system_version", "app_name", "app_version",
                "date_created", "ip", "country", "region",
            )
        ).encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def authorization_record(auth) -> dict:
    return {
        "id": _fingerprint(auth),
        "current": bool(getattr(auth, "current", False)),
        "device_model": str(getattr(auth, "device_model", "") or ""),
        "platform": str(getattr(auth, "platform", "") or ""),
        "system_version": str(getattr(auth, "system_version", "") or ""),
        "app_name": str(getattr(auth, "app_name", "") or ""),
        "app_version": str(getattr(auth, "app_version", "") or ""),
        "created_epoch": _epoch(getattr(auth, "date_created", None)),
        "created_at": _iso(getattr(auth, "date_created", None)),
        "active_epoch": _epoch(getattr(auth, "date_active", None)),
        "active_at": _iso(getattr(auth, "date_active", None)),
        "ip": str(getattr(auth, "ip", "") or ""),
        "country": str(getattr(auth, "country", "") or ""),
        "region": str(getattr(auth, "region", "") or ""),
    }


def build_authorization_snapshot(authorizations) -> dict:
    records = [authorization_record(item) for item in list(authorizations or [])]
    current = next((item for item in records if item.get("current")), None)
    others = [item for item in records if not item.get("current")]
    current_created = float((current or {}).get("created_epoch", 0) or 0)
    older = []
    newer_or_unknown = []
    for item in others:
        created = float(item.get("created_epoch", 0) or 0)
        if current_created > 0 and created > 0 and created <= current_created:
            older.append(item)
        else:
            newer_or_unknown.append(item)
    return {
        "current": current,
        "others": others,
        "older": older,
        "newer_or_unknown": newer_or_unknown,
        "total": len(records),
    }


def compare_with_baseline(snapshot: dict, baseline_ids) -> dict:
    baseline = {str(value) for value in (baseline_ids or []) if str(value)}
    others = list(snapshot.get("others", []) or [])
    current_ids = {str(item.get("id", "")) for item in others if str(item.get("id", ""))}
    return {
        "baseline_remaining_ids": sorted(current_ids & baseline),
        "new_ids": sorted(current_ids - baseline),
        "gone_ids": sorted(baseline - current_ids),
        "other_count": len(others),
        "older_count": len(snapshot.get("older", []) or []),
        "newer_or_unknown_count": len(snapshot.get("newer_or_unknown", []) or []),
    }
