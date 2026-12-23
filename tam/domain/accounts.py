"""Stable account identity helpers shared by scheduler and queues."""
from __future__ import annotations

import re


def scheduler_account_id(acc):
    """Stable scheduler id; unlike phone/session it survives account reorganisation."""
    return str(acc.get("id") or acc.get("telegram_user_id") or acc.get("session") or acc.get("phone") or "").strip()


def contact_queue_account_id(acc):
    return str(acc.get("phone") or acc.get("session") or acc.get("id") or "").strip()


def normalise_contact_phone_target(target):
    text = str(target or "").strip()
    if not text.startswith("+"):
        return ""
    digits = re.sub(r"\D", "", text)
    return f"+{digits}" if digits else ""
