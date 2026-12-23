"""Outbound gate: may this account send anything right now?

Pure rule set used by the Telegram transport. The caller supplies the
settings mapping and a persistence callback for recovered FloodWait state.
"""
from __future__ import annotations

import time


def outbound_verdict(acc, config_data, *, now=None, on_unpause=None):
    """Return whether an account may send anything without bypassing limits."""
    current = time.time() if now is None else float(now)
    if str(acc.get("folder", "active")) != "active":
        return False, f"Папка: {acc.get('folder')}"
    if str(acc.get("operator_state", "active")) != "active":
        return False, f"Состояние: {acc.get('operator_state')}"
    if str(acc.get("connection_mode", "")) == "blocked":
        return False, "Подключение заблокировано политикой прокси"
    if acc.get("telegram_restricted"):
        return False, "Telegram сообщает ограничение учётной записи"
    if acc.get("proxy_required"):
        if not acc.get("proxy_id") or not acc.get("proxy"):
            return False, "Обязательный прокси не назначен"
        if str(acc.get("proxy_route_status", "unverified")) not in {"verified", "ok"}:
            return False, "Маршрут обязательного прокси не подтверждён"
    spam_status = str(acc.get("spam_bot_status", "not_checked") or "not_checked")
    if (
        config_data.get("spam_check_enabled", True)
        and config_data.get("spam_fail_closed_unknown", True)
        and spam_status in {"not_checked", "unknown", "error"}
    ):
        return False, "SpamBot ещё не подтвердил отсутствие ограничений"
    status = acc.get("status", "")
    if status.startswith(("🔴", "🟠", "⚪")):
        return False, status or "Аккаунт требует проверки"
    if status.startswith("🟡") and not acc.get("outbound_paused"):
        return False, status

    if not acc.get("outbound_paused"):
        return True, ""

    reason = acc.get("outbound_pause_reason", "Ограничение")
    if reason == "FloodWait":
        cooldown_until = float(acc.get("cooldown_until", 0) or 0)
        remaining_exact = cooldown_until - current
        if remaining_exact > 0:
            remaining = int(remaining_exact) + 1
            return False, f"FloodWait: осталось {remaining} сек."

        acc["outbound_paused"] = False
        acc.pop("outbound_pause_reason", None)
        acc.pop("cooldown_until", None)
        acc["manual_review_required"] = False
        if acc.get("status", "").startswith("🟡 FloodWait"):
            acc["status"] = "🟢 Валид"
        if on_unpause is not None:
            on_unpause(acc)
        return True, ""

    if reason == "PeerFlood":
        return False, "PeerFlood: нужна ручная проверка аккаунта"
    return False, "Исходящие действия остановлены до ручной проверки"
