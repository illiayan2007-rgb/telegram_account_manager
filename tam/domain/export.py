"""Export helpers: account selection, folder naming, result bookkeeping."""
from __future__ import annotations

import time


def safe_export_folder_name(value, fallback="account"):
    cleaned = "".join(
        char if char.isalnum() or char in ("+", "-", "_") else "_"
        for char in str(value or "")
    ).strip("._ ")
    return (cleaned[:80] or fallback)


def select_accounts_for_export(accounts, country, requested_count):
    country_name = str(country or "Все страны")
    available_accounts = [
        account for account in accounts
        if country_name == "Все страны"
        or str(account.get("country", "") or "🌐 Другое") == country_name
    ]
    available_count = len(available_accounts)
    try:
        count = int(str(requested_count).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("Количество должно быть целым числом") from exc
    if available_count == 0:
        raise ValueError("Для выбранной страны нет аккаунтов")
    if count < 1 or count > available_count:
        raise ValueError(f"Введите количество от 1 до {available_count}")
    return available_accounts[:count], available_count


def record_account_export_result(account, export_format, batch_id, components, completed_at=None):
    exported_components = sorted({str(item) for item in components if str(item)})
    required_components = {
        "session": {"session"},
        "tdata": {"tdata"},
        "both": {"session", "tdata"},
    }.get(str(export_format), set())
    complete = bool(required_components) and required_components.issubset(exported_components)
    attempt_at = completed_at or time.strftime("%Y-%m-%d %H:%M:%S")
    account["last_export_attempt_at"] = attempt_at
    account["last_export_attempt_status"] = (
        "complete" if complete else "partial" if exported_components else "failed"
    )
    account["last_export_components"] = exported_components
    if complete:
        account["exported"] = True
        account["exported_at"] = attempt_at
        account["exported_epoch"] = time.time()
        account["exported_format"] = str(export_format)
        account["export_batch_id"] = str(batch_id)
        account["export_country"] = str(account.get("country", "") or "🌐 Другое")
        account["export_count"] = max(0, int(account.get("export_count", 0) or 0)) + 1
    return complete


def exported_accounts_for_country(accounts, country):
    country_name = str(country or "")
    return [
        account for account in accounts
        if bool(account.get("exported"))
        and str(account.get("country", "") or "🌐 Другое") == country_name
    ]
