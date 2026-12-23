import hashlib
import hmac
import json
import os
import random
import re
import threading
import time
import unicodedata
import uuid
from copy import deepcopy
from datetime import datetime
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo

try:
    import phonenumbers
except ImportError:  # Optional fallback keeps old portable installs readable.
    phonenumbers = None

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
DATABASE_FILE = BASE_DIR / "manager.db"
SESSIONS_DIR = BASE_DIR / "sessions"
AVATARS_DIR = BASE_DIR / "avatars"
PROFILE_PACKS_DIR = BASE_DIR / "profile_packs"
CUSTOM_GEOS_FILE = BASE_DIR / "custom_geos.json"
COUNTRY_CATALOG_FILE = BASE_DIR / "country_catalog.json"
PARSED_DATA_DIR = BASE_DIR / "parsed_data"
TDATA_EXPORT_DIR = BASE_DIR / "tdata_exports"
LOGS_DIR = BASE_DIR / "logs"
LOG_FILE = LOGS_DIR / "app.log"
AUDIT_LOG_FILE = LOGS_DIR / "actions.jsonl"
DIAGNOSTICS_DIR = BASE_DIR / "diagnostics"
QUARANTINE_DIR = BASE_DIR / "quarantine"
BACKUPS_DIR = BASE_DIR / "backups"
RESTORE_STAGE_DIR = BASE_DIR / ".restore_pending"
_JSON_WRITE_LOCK = threading.RLock()
_AUDIT_WRITE_LOCK = threading.RLock()

CLIENT_PROFILE_SCHEMA_VERSION = 1
API_POOL_SCHEMA_VERSION = 2

# Встроенные пары используются как целостные шаблоны. Одна API-пара не должна
# одновременно изображать Android, iOS и Desktop, как это было в старом пуле.
BUILTIN_API_PROFILES = [
    {
        "client_type": "telegram_android", "platform": "android",
        "api_id": 4, "api_hash": "014b35b6184100b085b0d0572f9b5103",
        "name": "Telegram Android", "lang_pack": "android", "builtin": True,
    },
    {
        "client_type": "telegram_android_x", "platform": "android",
        "api_id": 21724, "api_hash": "3e0cb5efcd52300aec5994fdfc5bdc16",
        "name": "Telegram X", "lang_pack": "android", "builtin": True,
    },
    {
        "client_type": "telegram_desktop", "platform": "desktop",
        "api_id": 2040, "api_hash": "b18441a1ff607e10a989891a5462e627",
        "name": "Telegram Desktop", "lang_pack": "tdesktop", "builtin": True,
    },
    {
        "client_type": "telegram_ios", "platform": "ios",
        "api_id": 8, "api_hash": "727678d46e38714eb851b4e9f7596a24",
        "name": "Telegram iOS", "lang_pack": "ios", "builtin": True,
    },
]

for d in (
    SESSIONS_DIR, AVATARS_DIR, PROFILE_PACKS_DIR, PARSED_DATA_DIR, TDATA_EXPORT_DIR,
    LOGS_DIR, DIAGNOSTICS_DIR, BACKUPS_DIR
):
    d.mkdir(parents=True, exist_ok=True)

APP_LOCK_DEFAULT_PASSWORD = "192837465"
APP_LOCK_PBKDF2_ITERATIONS = 200_000
_APP_LOCK_DEFAULT_SALT_HEX = hashlib.sha256(
    b"telegram-account-manager-app-lock-default-v1"
).digest()[:16].hex()


def hash_app_lock_password(password, salt_hex=None):
    """Return (salt_hex, pbkdf2_sha256_hex) without storing the plaintext password."""
    password = str(password or "")
    if not password:
        raise ValueError("Пароль программы не может быть пустым")
    if salt_hex:
        try:
            salt = bytes.fromhex(str(salt_hex))
        except ValueError as exc:
            raise ValueError("Некорректная соль пароля программы") from exc
    else:
        salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, APP_LOCK_PBKDF2_ITERATIONS
    )
    return salt.hex(), digest.hex()


def verify_app_lock_password(password, salt_hex, password_hash):
    """Verify an application-lock password in constant time."""
    try:
        _salt, candidate = hash_app_lock_password(password, salt_hex=str(salt_hex or ""))
    except (TypeError, ValueError):
        return False
    expected = str(password_hash or "").strip().lower()
    return bool(expected) and hmac.compare_digest(candidate.lower(), expected)


_APP_LOCK_DEFAULT_SALT, _APP_LOCK_DEFAULT_HASH = hash_app_lock_password(
    APP_LOCK_DEFAULT_PASSWORD, _APP_LOCK_DEFAULT_SALT_HEX
)


DEFAULT_CONFIG = {
    "accounts": [],
    "proxies": [],
    "api_pool_schema_version": API_POOL_SCHEMA_VERSION,
    "api_pools": deepcopy(BUILTIN_API_PROFILES),
    "default_client_type": "telegram_android",
    "theme": "⚡ Neon Pulse",
    "ui_open_maximized": True,
    "ui_minimize_to_tray_on_close": True,
    "ui_font_size": 11,
    "ui_scale_percent": 100,
    "ui_visual_schema_version": 2,
    "maintenance_mode": False,
    "desktop_notifications_enabled": True,
    "desktop_notification_min_level": "info",
    "connectivity_watch_enabled": True,
    "connectivity_watch_interval_seconds": 30,
    "autopilot_task_watchdog_seconds": 900,
    "problem_center_refresh_seconds": 5,
    "state_snapshots_enabled": True,
    "state_snapshot_interval_hours": 6,
    "state_snapshot_retention_count": 10,
    "windows_autostart_enabled": False,
    "graceful_update_wait_seconds": 60,
    "autopilot_proxy_health_enabled": True,
    "autopilot_proxy_health_interval_minutes": 15,
    "autopilot_proxy_health_batch_size": 4,
    "autopilot_proxy_recovery_accounts_per_run": 8,
    "autopilot_system_check_enabled": True,
    "autopilot_system_check_interval_minutes": 20,
    "runtime_metrics_retention_days": 14,
    "runtime_metrics_max_records": 20000,
    "app_lock_enabled": True,
    "app_lock_password_salt": _APP_LOCK_DEFAULT_SALT,
    "app_lock_password_hash": _APP_LOCK_DEFAULT_HASH,
    "ai_provider_mode": "auto",
    "ai_free_openrouter_enabled": True,
    "ai_openrouter_api_key": "",
    "ai_openrouter_url": "https://openrouter.ai/api/v1/chat/completions",
    "ai_openrouter_free_model": "openrouter/free",
    "ai_local_enabled": False,
    "ai_local_url": "http://127.0.0.1:11434/v1/chat/completions",
    "ai_local_model": "qwen3:4b",
    "ai_local_timeout_seconds": 8,
    "ai_paid_fallback_enabled": False,
    "ai_paid_api_key": "",
    "ai_paid_api_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "ai_paid_model": "gemini-2.5-flash-lite",
    "ai_paid_input_price_per_million": 0.10,
    "ai_paid_output_price_per_million": 0.40,
    "ai_monthly_budget_usd": 3.0,
    "ai_max_output_tokens": 80,
    "ai_request_timeout_seconds": 20,
    "ai_api_key": "",
    "ai_api_url": "https://api.groq.com/openai/v1/chat/completions",
    "ai_model": "openai/gpt-oss-20b",
    "ai_custom_input_price_per_million": 0.0,
    "ai_custom_output_price_per_million": 0.0,
    "ai_system_prompt": "Ти звичайний користувач Telegram. Відповідай коротко, природно та дружньо українською або російською мовою.",
    "ai_reply_delay_min": 3,
    "ai_reply_delay_max": 7,
    "ai_reply_window_seconds": 600,
    "ai_max_replies_per_window": 3,
    "ai_history_messages": 6,
    "ai_typing_enabled": True,
    "ai_typing_read_delay_min": 1,
    "ai_typing_read_delay_max": 3,
    "ai_typing_chars_per_second": 7,
    "ai_typing_min_seconds": 2,
    "ai_typing_max_seconds": 10,
    "ai_allowed_contacts": [],
    "ai_contacts_only": True,
    "ai_managed_dialogs_enabled": False,
    "ai_managed_start_days": 7,
    "ai_managed_daily_min": 30,
    "ai_managed_daily_max": 40,
    "ai_managed_dialog_turns_min": 4,
    "ai_managed_dialog_turns_max": 8,
    "ai_managed_pair_cooldown_min_minutes": 20,
    "ai_managed_pair_cooldown_max_minutes": 60,
    "ai_managed_starter_tick_seconds": 10,
    "ai_managed_max_active_pairs": 5,
    "ai_managed_dialog_prompt": "Проведи короткий естественный дружеский диалог. Отвечай только одним сообщением, без списков и без упоминания, что ты AI.",
    "safe_mode_auto_ai": True,
    "session_guard_enabled": True,
    "session_guard_delay_days": 3,
    "session_guard_check_interval_hours": 12,
    "session_guard_pause_on_risk": True,
    "session_guard_auto_prompt": True,
    "session_guard_auto_prompt_cooldown_hours": 6,
    "session_guard_protected_check_interval_minutes": 15,
    "session_guard_error_retry_minutes": 30,
    "safe_mode_auto_profile": True,
    "safe_mode_auto_2fa": True,
    "safe_mode_diagnostics_on_start": True,
    "safe_mode_health_on_start": True,
    "test_mode": False,
    "autopilot_window_start": "12:00",
    "autopilot_window_end": "20:00",
    "autopilot_scheduler_tick_seconds": 5,
    "ap_batch_size": 10,
    "autopilot_session_cooldown_min_seconds": 2,
    "autopilot_session_cooldown_max_seconds": 5,
    "autopilot_resume_after_restart": True,
    "autopilot_desired_running": False,
    "autopilot_startup_delay_seconds": 20,
    "autopilot_schedule_spread_seconds": 60,
    "autopilot_priority_aging_minutes": 15,
    "autopilot_priority_aging_max_boost": 15,
    "autopilot_worker_shutdown_timeout_seconds": 30,
    "account_sheet_sync_enabled": True,
    "account_sheet_live_sync_enabled": True,
    "account_sheet_live_sync_delay_seconds": 3,
    "account_sheet_sync_interval_minutes": 5,
    "account_sheet_include_passwords": False,
    "account_sheet_excel_enabled": False,
    "account_sheet_excel_path": "",
    "account_sheet_excel_sheet_name": "Аккаунты",
    "account_sheet_google_enabled": False,
    "account_sheet_google_credentials_path": "",
    "account_sheet_google_url": "",
    "account_sheet_google_worksheet": "Аккаунты",
    "contact_queue_autorun_enabled": False,
    "contact_queue_all_active_accounts": True,
    "contact_queue_mode": "mutual_managed",
    "contact_queue_daily_min": 1,
    "contact_queue_daily_max": 3,
    "contact_queue_delay_min_seconds": 1800,
    "contact_queue_delay_max_seconds": 5400,
    "contact_queue_max_attempts": 2,
    "contact_queue_start_days": 6,
    "contact_queue_require_2fa": True,
    "contact_queue_match_geo": True,
    "contact_queue_targets": [],
    "group_join_enabled": False,
    "group_join_start_days": 7,
    "group_join_daily_min": 1,
    "group_join_daily_max": 3,
    "group_join_max_attempts_per_day": 5,
    "group_join_max_accounts_per_group": 3,  # 0 = unlimited; counts only current active pool
    "group_join_delay_min_seconds": 2700,
    "group_join_delay_max_seconds": 7200,
    "group_join_global_delay_seconds": 0,
    "group_join_already_pause_seconds": 0,
    "group_join_request_pause_seconds": 0,
    "group_join_error_pause_seconds": 60,
    "group_join_approval_retry_seconds": 21600,
    "group_join_error_retry_seconds": 1800,
    "group_join_floodwait_extra_seconds": 0,
    "group_join_max_parallel": 3,
    "group_join_targets": [],
    # Autonomous discovery: each account searches Telegram for public
    # supergroups by these topics and registers them as join targets.
    "group_join_discover_enabled": False,
    "group_join_discover_queries": ["чат", "общение", "новости", "знакомства"],
    "group_join_discover_min_members": 100,
    "group_join_discover_max_members": 0,  # 0 = no upper limit
    "group_join_discover_cooldown_minutes": 360,
    "group_read_enabled": False,
    "group_read_mark_read": True,
    "group_read_prioritize_unread": True,
    "group_read_skip_without_new": True,
    "group_read_daily_min": 1,
    "group_read_daily_max": 3,
    "group_read_messages_min": 5,
    "group_read_messages_max": 15,
    "group_read_dynamic_view_enabled": True,
    "group_read_view_min_seconds": 5,
    "group_read_view_max_seconds": 30,
    "group_read_view_base_seconds": 2,
    "group_read_chars_per_second": 18,
    "group_read_media_extra_seconds": 3,
    "group_read_first_delay_seconds": 300,
    "group_read_delay_min_seconds": 1800,
    "group_read_delay_max_seconds": 5400,
    "group_read_global_delay_seconds": 0,
    "group_read_error_retry_seconds": 1800,
    "group_read_no_new_retry_seconds": 600,
    "group_read_floodwait_extra_seconds": 0,
    "group_read_max_parallel": 3,
    "presence_refresh_enabled": True,
    "presence_refresh_start_days": 3,
    "presence_refresh_interval_days": 3,
    "presence_last_seen_privacy": "nobody",
    "presence_online_seconds": 5,
    "ap_profile_days": 3,
    "ap_auto_2fa_days": 5,
    "ap_twofa_retry_minutes": 30,
    "ap_custom_2fa_pwd": "1",
    "proxy_auto_assign_by_geo": True,
    "proxy_require_for_new_accounts": True,
    "proxy_discovery_proxy_id": "",
    "proxy_default_sticky_minutes": 30,
    "proxy_default_max_parallel": 1,
    "proxy_default_max_accounts": 1,
    "proxy_unique_ip_required": True,
    "proxy_unique_ip_attempts": 5,
    "proxy_route_identity_ttl_minutes": 30,
    "proxy_test_timeout_seconds": 12,
    "proxy_require_verified_geo_for_assignment": True,
    "proxy_disable_on_geo_mismatch": True,
    "proxy_identity_timeout_seconds": 12,
    "profile_retry_minutes": 60,
    "profile_username_attempts": 5,
    "profile_female_percent": 50,
    # Совместимый ключ оставлен для старых config.json, но начиная с v15.16
    # видимый профиль всегда получает ровно одну случайную аватарку.
    "profile_photos_per_account": 1,
    "profile_phone_visibility": "no_change",
    "profile_overwrite_existing_name": False,
    "profile_overwrite_existing_bio": False,
    "profile_overwrite_existing_avatar": False,
    "profile_apply_privacy": True,
    "health_check_interval_hours": 12,
    "health_check_enabled": True,
    "health_check_on_start": True,
    "health_check_start_delay_seconds": 60,
    "spam_check_enabled": True,
    "spam_check_interval_hours": 24,
    "spam_check_timeout_seconds": 25,
    "spam_fail_closed_unknown": True,
    "safe_adaptation_enabled": True,
    "safe_adaptation_days": 3,
    "safe_adaptation_checkpoints": 3,
    "safe_adaptation_interval_hours": 24,
    "auto_stop_banned_threshold": 3,
    "auto_stop_spam_threshold": 2,
    "auto_stop_floodwait_threshold": 5,
    "auto_stop_proxy_error_threshold": 5,
    "backup_enabled": True,
    "backup_interval_hours": 24,
    "backup_retention_count": 10,
    "backup_retention_days": 7,
    "quarantine_retention_days": 7,
    "last_backup_at": "",
    "last_backup_encrypted": False,
    "account_page_size": 100,
    # 15.48: long-running stability / UI responsiveness.
    "runtime_housekeeping_enabled": True,
    "runtime_housekeeping_interval_minutes": 60,
    "runtime_ram_warning_mb": 1536,
    "runtime_log_max_mb": 10,
    "runtime_log_backup_count": 5,
    "runtime_ai_cache_ttl_hours": 24,
    "runtime_ai_cache_max_dialogs": 500,
    "runtime_event_retention_days": 90,
    "runtime_job_retention_days": 30,
    "ui_perf_log_threshold_ms": 100,
    "test_mode_generate_ai": False,
}

THEMES = {
    "⚡ Neon Pulse": {
        "bg": "#0a1020", "fg": "#edf4ff", "card_bg": "#111a31",
        "accent": "#4fd6ff", "accent_text": "#08111d", "entry_bg": "#182443",
        "entry_fg": "#edf4ff", "tree_bg": "#0f1730", "tree_fg": "#edf4ff",
        "tree_sel": "#243962", "log_bg": "#08111d", "log_fg": "#80ffd1", "border": "#2d3e66",
        "accent2": "#9c6bff", "success": "#62e6b3", "warning": "#ffcc66", "danger": "#ff6b8a"
    },
    "🌌 Aurora Blue": {
        "bg": "#0c1326", "fg": "#eaf2ff", "card_bg": "#131d35",
        "accent": "#7c9cff", "accent_text": "#0c1326", "entry_bg": "#1b2948",
        "entry_fg": "#eaf2ff", "tree_bg": "#10192f", "tree_fg": "#eaf2ff",
        "tree_sel": "#29406e", "log_bg": "#09101e", "log_fg": "#9cf2ff", "border": "#2e456f",
        "accent2": "#a984ff", "success": "#70e1b0", "warning": "#ffd166", "danger": "#ff718d"
    },
    "🌙 Тёмная (Dark Slate)": {
        "bg": "#1e1e2e", "fg": "#cdd6f4", "card_bg": "#181825", 
        "accent": "#89b4fa", "accent_text": "#11111b", "entry_bg": "#313244", 
        "entry_fg": "#cdd6f4", "tree_bg": "#181825", "tree_fg": "#cdd6f4", 
        "tree_sel": "#45475a", "log_bg": "#11111b", "log_fg": "#a6e3a1", "border": "#313244"
    },
    "☀️ Чистая Светлая": {
        "bg": "#f8f9fa", "fg": "#212529", "card_bg": "#ffffff", 
        "accent": "#0d6efd", "accent_text": "#ffffff", "entry_bg": "#ffffff", 
        "entry_fg": "#212529", "tree_bg": "#ffffff", "tree_fg": "#212529", 
        "tree_sel": "#cfe2ff", "log_bg": "#f1f3f5", "log_fg": "#0f5132", "border": "#dee2e6"
    },
    "🧛‍♂️ Dracula Theme": {
        "bg": "#282a36", "fg": "#f8f8f2", "card_bg": "#21222c", 
        "accent": "#bd93f9", "accent_text": "#282a36", "entry_bg": "#44475a", 
        "entry_fg": "#f8f8f2", "tree_bg": "#21222c", "tree_fg": "#f8f8f2", 
        "tree_sel": "#6272a4", "log_bg": "#191a21", "log_fg": "#50fa7b", "border": "#44475a"
    },
    "🌲 Nord Frost": {
        "bg": "#2e3440", "fg": "#eceff4", "card_bg": "#3b4252", 
        "accent": "#88c0d0", "accent_text": "#2e3440", "entry_bg": "#434c5e", 
        "entry_fg": "#eceff4", "tree_bg": "#3b4252", "tree_fg": "#eceff4", 
        "tree_sel": "#4c566a", "log_bg": "#242933", "log_fg": "#a3be8c", "border": "#4c566a"
    },
    "🌿 Emerald Matrix": {
        "bg": "#0f1710", "fg": "#e2e8f0", "card_bg": "#162218", 
        "accent": "#22c55e", "accent_text": "#0f1710", "entry_bg": "#1e3a22", 
        "entry_fg": "#e2e8f0", "tree_bg": "#162218", "tree_fg": "#e2e8f0", 
        "tree_sel": "#27502c", "log_bg": "#0a0f0b", "log_fg": "#4ade80", "border": "#1e3a22"
    },
    "☁️ Soft Light": {
        "bg": "#f5f7fb", "fg": "#202b3f", "card_bg": "#ffffff",
        "accent": "#4c7dff", "accent_text": "#ffffff", "entry_bg": "#ffffff",
        "entry_fg": "#202b3f", "tree_bg": "#ffffff", "tree_fg": "#202b3f",
        "tree_sel": "#dbe7ff", "log_bg": "#eef3fb", "log_fg": "#1c6b45", "border": "#d5deef"
    }
}

COUNTRY_RULES = [
    ("+380", "🇺🇦 Украина"), ("+57", "🇨🇴 Колумбия"), ("+62", "🇮🇩 Индонезия"),
    ("+373", "🇲🇩 Молдова"),
    ("+48", "🇵🇱 Польша"), ("+76", "🇰🇿 Казахстан"), ("+77", "🇰🇿 Казахстан"),
    ("+7", "🇷🇺 Россия"), ("+1", "🇺🇸 США"),
    ("+55", "🇧🇷 Бразилия"), ("+84", "🇻🇳 Вьетнам"), ("+44", "🇬🇧 Великобритания"),
    ("+49", "🇩🇪 Германия"),
]

COUNTRIES_MAP = {
    "🇺🇦 Украина": {"id": "1", "code": "+380"}, "🇨🇴 Колумбия": {"id": "33", "code": "+57"},
    "🇮🇩 Индонезия": {"id": "6", "code": "+62"},
    "🇰🇿 Казахстан": {"id": "2", "code": "+7"}, "🇷🇺 Россия": {"id": "2", "code": "+7"},
    "🇰🇿/🇷🇺 СНГ": {"id": "2", "code": "+7"},
    "🇵🇱 Польша": {"id": "15", "code": "+48"}, "🇺🇸 США": {"id": "12", "code": "+1"},
    "🇧🇷 Бразилия": {"id": "73", "code": "+55"}, "🇻🇳 Вьетнам": {"id": "10", "code": "+84"},
    "🇬🇧 Великобритания": {"id": "16", "code": "+44"}, "🇩🇪 Германия": {"id": "43", "code": "+49"},
    "🇲🇩 Молдова": {"id": "0", "code": "+373"},
    "🇨🇦 Канада": {"id": "0", "code": "+1"},
    "🌐 Другое": {"id": "0", "code": ""}
}

GEO_NAMES = {
    "🇺🇦 Украина": {
        "male": {"first": ["Олександр", "Максим", "Андрій", "Дмитро", "Артем", "Богдан"], "last": ["Мельник", "Шевченко", "Бойко", "Коваленко", "Бондаренко", "Коваль"]},
        "female": {"first": ["Софія", "Анна", "Марія", "Олена", "Вікторія", "Катерина"], "last": ["Мельник", "Шевченко", "Бойко", "Коваленко", "Бондаренко", "Коваль"]},
    },
    "🇰🇿 Казахстан": {
        "male": {"first": ["Данияр", "Алихан", "Нурлан", "Ержан", "Арман", "Максим"], "last": ["Ахметов", "Сериков", "Садыков", "Нурбаев", "Омаров", "Ким"]},
        "female": {"first": ["Алия", "Аружан", "Динара", "Айгерим", "Жанна", "Елена"], "last": ["Ахметова", "Серикова", "Садыкова", "Нурбаева", "Омарова", "Ким"]},
    },
    "🇷🇺 Россия": {
        "male": {"first": ["Александр", "Дмитрий", "Максим", "Артём", "Михаил", "Илья"], "last": ["Иванов", "Смирнов", "Кузнецов", "Попов", "Васильев", "Соколов"]},
        "female": {"first": ["Анна", "Мария", "Елена", "София", "Алина", "Виктория"], "last": ["Иванова", "Смирнова", "Кузнецова", "Попова", "Васильева", "Соколова"]},
    },
    "🇰🇿/🇷🇺 СНГ": {
        "male": {"first": ["Александр", "Данияр", "Максим", "Арман", "Дмитрий"], "last": ["Иванов", "Ахметов", "Смирнов", "Садыков", "Ким"]},
        "female": {"first": ["Анна", "Алия", "Мария", "Аружан", "Елена"], "last": ["Иванова", "Ахметова", "Смирнова", "Садыкова", "Ким"]},
    },
    "🇺🇸 США": {
        "male": {"first": ["James", "John", "Robert", "Michael", "Daniel", "David"], "last": ["Smith", "Johnson", "Williams", "Brown", "Jones", "Miller"]},
        "female": {"first": ["Mary", "Patricia", "Jennifer", "Emily", "Olivia", "Samantha"], "last": ["Smith", "Johnson", "Williams", "Brown", "Jones", "Miller"]},
    },
    "🇨🇴 Колумбия": {
        "male": {"first": ["Santiago", "Mateo", "Sebastián", "Nicolás", "Daniel", "Andrés"], "last": ["Rodríguez", "Gómez", "Martínez", "López", "García", "Hernández"]},
        "female": {"first": ["Valentina", "Mariana", "Camila", "Daniela", "Laura", "Sofía"], "last": ["Rodríguez", "Gómez", "Martínez", "López", "García", "Hernández"]},
    },
    "🇮🇩 Индонезия": {
        "male": {"first": ["Aditya", "Rizky", "Dimas", "Fajar", "Bima", "Arif"], "last": ["Saputra", "Pratama", "Wijaya", "Nugroho", "Santoso", "Hidayat"]},
        "female": {"first": ["Ayu", "Putri", "Siti", "Dewi", "Nabila", "Intan"], "last": ["Lestari", "Permata", "Sari", "Wijaya", "Santoso", "Hidayat"]},
    },
    "🇵🇱 Польша": {
        "male": {"first": ["Jakub", "Jan", "Mateusz", "Kacper", "Michał", "Piotr"], "last": ["Nowak", "Kowalski", "Wiśniewski", "Wójcik", "Kamiński", "Lewandowski"]},
        "female": {"first": ["Zuzanna", "Julia", "Maja", "Natalia", "Aleksandra", "Katarzyna"], "last": ["Nowak", "Kowalska", "Wiśniewska", "Wójcik", "Kamińska", "Lewandowska"]},
    },
    "🇧🇷 Бразилия": {
        "male": {"first": ["João", "Gabriel", "Lucas", "Pedro", "Rafael", "Bruno"], "last": ["Silva", "Santos", "Oliveira", "Souza", "Pereira", "Costa"]},
        "female": {"first": ["Ana", "Mariana", "Beatriz", "Camila", "Larissa", "Juliana"], "last": ["Silva", "Santos", "Oliveira", "Souza", "Pereira", "Costa"]},
    },
    "🇻🇳 Вьетнам": {
        "male": {"first": ["Minh", "Huy", "Nam", "Tuan", "Quang", "Duc"], "last": ["Nguyen", "Tran", "Le", "Pham", "Hoang", "Vu"]},
        "female": {"first": ["Linh", "Trang", "Mai", "Thao", "Huong", "Anh"], "last": ["Nguyen", "Tran", "Le", "Pham", "Hoang", "Vu"]},
    },
    "🇬🇧 Великобритания": {
        "male": {"first": ["Oliver", "George", "Harry", "Jack", "Thomas", "James"], "last": ["Smith", "Jones", "Taylor", "Brown", "Wilson", "Davies"]},
        "female": {"first": ["Olivia", "Amelia", "Emily", "Sophie", "Grace", "Charlotte"], "last": ["Smith", "Jones", "Taylor", "Brown", "Wilson", "Davies"]},
    },
    "🇩🇪 Германия": {
        "male": {"first": ["Lukas", "Leon", "Felix", "Jonas", "Paul", "Niklas"], "last": ["Müller", "Schmidt", "Schneider", "Fischer", "Weber", "Meyer"]},
        "female": {"first": ["Emma", "Mia", "Hannah", "Lea", "Lina", "Sophie"], "last": ["Müller", "Schmidt", "Schneider", "Fischer", "Weber", "Meyer"]},
    },
    "🌐 Другое": {
        "male": {"first": ["Alex", "Max", "Daniel", "David", "Leo"], "last": ["Smith", "Johnson", "Brown", "Miller", "Wilson"]},
        "female": {"first": ["Anna", "Emma", "Sofia", "Mia", "Laura"], "last": ["Smith", "Johnson", "Brown", "Miller", "Wilson"]},
    },
}

PROFILE_GENDER_LABELS = {"male": "Мужской", "female": "Женский", "unknown": "Не определён"}
PROFILE_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_USERNAME_TEMPLATES = [
    "{first}{last}{rand2}", "{first}_{last}{rand2}",
    "{first}{rand4}", "{first}_{last_initial}{rand3}",
]

COUNTRY_SESSION_FOLDERS = {
    "🇺🇦 Украина": "Ukraine",
    "🇰🇿 Казахстан": "Kazakhstan",
    "🇷🇺 Россия": "Russia",
    "🇰🇿/🇷🇺 СНГ": "CIS",
    "🇨🇴 Колумбия": "Colombia",
    "🇮🇩 Индонезия": "Indonesia",
    "🇵🇱 Польша": "Poland",
    "🇺🇸 США": "USA",
    "🇧🇷 Бразилия": "Brazil",
    "🇻🇳 Вьетнам": "Vietnam",
    "🇬🇧 Великобритания": "United_Kingdom",
    "🇩🇪 Германия": "Germany",
    "🇲🇩 Молдова": "Moldova",
    "🇨🇦 Канада": "Canada",
    "🌐 Другое": "Other",
}

UNSORTED_SESSION_FOLDER = "Unsorted"

DEVICE_MODELS_POOL = [
    # Реальные сочетания model/SDK. Для новых Session используются только
    # Android и Telegram X; Desktop сохраняется для TData и готовых JSON.
    {"client_type": "telegram_android", "platform": "android", "device_model": "Samsung SM-S918B", "system_version": "SDK 34", "app_version": "11.3.2 (53932)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_android", "platform": "android", "device_model": "Samsung SM-S911B", "system_version": "SDK 33", "app_version": "11.3.2 (53932)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_android", "platform": "android", "device_model": "Google Pixel 8 Pro", "system_version": "SDK 34", "app_version": "11.3.2 (53932)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_android", "platform": "android", "device_model": "Xiaomi 2306EPN60G", "system_version": "SDK 33", "app_version": "11.3.2 (53932)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_android", "platform": "android", "device_model": "OnePlus CPH2581", "system_version": "SDK 34", "app_version": "11.3.2 (53932)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_android_x", "platform": "android", "device_model": "Samsung SM-A546B", "system_version": "SDK 33", "app_version": "8.4.1 (2522)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_android_x", "platform": "android", "device_model": "Google Pixel 7a", "system_version": "SDK 33", "app_version": "8.4.1 (2522)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_android_x", "platform": "android", "device_model": "Xiaomi 22101316G", "system_version": "SDK 33", "app_version": "8.4.1 (2522)", "lang_pack": "android", "device_class": 3},
    {"client_type": "telegram_desktop", "platform": "desktop", "device_model": "PC 64bit", "system_version": "Windows 11", "app_version": "6.8.2 x64", "lang_pack": "tdesktop", "device_class": 0},
]

COUNTRY_CLIENT_LOCALES = {
    "🇺🇦 Украина": ("uk", "uk-UA", "Europe/Kyiv"),
    "🇰🇿 Казахстан": ("ru", "ru-KZ", "Asia/Almaty"),
    "🇷🇺 Россия": ("ru", "ru-RU", "Europe/Moscow"),
    "🇰🇿/🇷🇺 СНГ": ("ru", "ru-RU", "Europe/Moscow"),
    "🇲🇩 Молдова": ("ro", "ro-MD", "Europe/Chisinau"),
    "🇵🇱 Польша": ("pl", "pl-PL", "Europe/Warsaw"),
    "🇩🇪 Германия": ("de", "de-DE", "Europe/Berlin"),
    "🇬🇧 Великобритания": ("en", "en-GB", "Europe/London"),
    "🇺🇸 США": ("en", "en-US", "America/New_York"),
    "🇨🇴 Колумбия": ("es", "es-CO", "America/Bogota"),
    "🇧🇷 Бразилия": ("pt", "pt-BR", "America/Sao_Paulo"),
    "🇻🇳 Вьетнам": ("vi", "vi-VN", "Asia/Ho_Chi_Minh"),
    "🇮🇩 Индонезия": ("id", "id-ID", "Asia/Jakarta"),
    "🇨🇦 Канада": ("en", "en-CA", "America/Toronto"),
}

_PHONE_REGION_LABELS = {
    "UA": "🇺🇦 Украина", "CO": "🇨🇴 Колумбия", "ID": "🇮🇩 Индонезия",
    "PL": "🇵🇱 Польша", "KZ": "🇰🇿 Казахстан", "RU": "🇷🇺 Россия",
    "US": "🇺🇸 США", "CA": "🇨🇦 Канада", "BR": "🇧🇷 Бразилия",
    "VN": "🇻🇳 Вьетнам", "GB": "🇬🇧 Великобритания", "DE": "🇩🇪 Германия",
    "MD": "🇲🇩 Молдова",
}

COUNTRY_CATALOG_ERRORS = []
COUNTRY_CATALOG = []
COUNTRY_CATALOG_BY_ISO = {}
COUNTRY_CATALOG_BY_LABEL = {}


def load_country_catalog(path=None):
    """Load the bundled full ISO/calling-code catalogue used by phone detection."""
    source = Path(path or COUNTRY_CATALOG_FILE)
    try:
        document = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        COUNTRY_CATALOG_ERRORS.append(f"country_catalog.json не прочитан: {exc}")
        return []
    entries = document.get("countries", []) if isinstance(document, dict) else []
    if not isinstance(entries, list) or not entries:
        COUNTRY_CATALOG_ERRORS.append("country_catalog.json: список countries пуст или повреждён")
        return []

    registered = []
    for index, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict):
            COUNTRY_CATALOG_ERRORS.append(
                f"country_catalog.json: GEO #{index} должно быть объектом"
            )
            continue
        iso_code = str(raw.get("iso_code", "") or "").strip().upper()
        label = str(raw.get("label", "") or "").strip()
        name_ru = str(raw.get("name_ru", "") or "").strip()
        calling_code = str(raw.get("calling_code", "") or "").strip()
        folder = str(raw.get("folder", "") or "").strip()
        if (
            not re.fullmatch(r"[A-Z]{2}", iso_code)
            or not label
            or not name_ru
            or not re.fullmatch(r"\+\d{1,4}", calling_code)
            or not re.fullmatch(r"[A-Za-z0-9_-]{2,48}", folder)
        ):
            COUNTRY_CATALOG_ERRORS.append(
                f"country_catalog.json: GEO #{index} заполнено некорректно"
            )
            continue
        if iso_code in COUNTRY_CATALOG_BY_ISO or label in COUNTRY_CATALOG_BY_LABEL:
            COUNTRY_CATALOG_ERRORS.append(
                f"country_catalog.json: GEO #{index} дублирует ISO или название"
            )
            continue
        entry = {
            "iso_code": iso_code,
            "label": label,
            "name_ru": name_ru,
            "calling_code": calling_code,
            "folder": folder,
            "shared_calling_code": bool(raw.get("shared_calling_code", False)),
        }
        COUNTRY_CATALOG.append(entry)
        COUNTRY_CATALOG_BY_ISO[iso_code] = entry
        COUNTRY_CATALOG_BY_LABEL[label] = entry
        COUNTRIES_MAP.setdefault(label, {"id": "0", "code": calling_code})
        COUNTRIES_MAP[label].update({
            "code": calling_code,
            "iso_code": iso_code,
            "folder": folder,
        })
        COUNTRY_SESSION_FOLDERS.setdefault(label, folder)
        COUNTRY_CLIENT_LOCALES.setdefault(label, ("en", "en-US", "UTC"))
        _PHONE_REGION_LABELS[iso_code] = label
        registered.append(entry)

    prefix_counts = {}
    for entry in registered:
        prefix_counts[entry["calling_code"]] = prefix_counts.get(entry["calling_code"], 0) + 1
    existing_rules = {(prefix, name) for prefix, name in COUNTRY_RULES}
    for entry in registered:
        rule = (entry["calling_code"], entry["label"])
        if prefix_counts[entry["calling_code"]] == 1 and rule not in existing_rules:
            COUNTRY_RULES.append(rule)
    COUNTRY_RULES.sort(key=lambda item: len(item[0]), reverse=True)
    return registered


load_country_catalog()


def country_iso_code(country_name):
    entry = COUNTRY_CATALOG_BY_LABEL.get(str(country_name or "").strip())
    return str((entry or {}).get("iso_code", ""))


def country_label_for_iso(iso_code, default="🌐 Другое"):
    entry = COUNTRY_CATALOG_BY_ISO.get(str(iso_code or "").strip().upper())
    return str((entry or {}).get("label") or default)


def country_catalog_labels():
    return [entry["label"] for entry in COUNTRY_CATALOG]


CUSTOM_GEO_ERRORS = []


def register_custom_geos(entries):
    """Register user GEO definitions without requiring Python code changes."""
    registered = []
    if not isinstance(entries, list):
        CUSTOM_GEO_ERRORS.append("custom_geos.json: поле geos должно быть списком")
        return registered
    for index, item in enumerate(entries, start=1):
        if not isinstance(item, dict):
            CUSTOM_GEO_ERRORS.append(f"custom_geos.json: GEO #{index} должно быть объектом")
            continue
        name = str(item.get("name", "") or "").strip()
        folder = str(item.get("folder", "") or "").strip()
        phone_prefix = str(item.get("phone_prefix", "") or "").strip()
        iso_code = str(item.get("iso_code", "") or "").strip().upper()
        lang_code = str(item.get("lang_code", "en") or "en").strip().lower()
        system_lang_code = str(item.get("system_lang_code", "en-US") or "en-US").strip()
        timezone_name = str(item.get("timezone", "UTC") or "UTC").strip()
        errors = []
        if not name or len(name) > 80:
            errors.append("name обязателен и должен быть короче 81 символа")
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,48}", folder):
            errors.append("folder: только A-Z, 0-9, _ и - (2–48 символов)")
        if not re.fullmatch(r"\+\d{1,4}", phone_prefix):
            errors.append("phone_prefix должен выглядеть как +90")
        if not re.fullmatch(r"[A-Z]{2}", iso_code):
            errors.append("iso_code должен содержать две латинские буквы")
        if not re.fullmatch(r"[a-z]{2,3}", lang_code):
            errors.append("lang_code должен выглядеть как tr или eng")
        if not system_lang_code or len(system_lang_code) > 20:
            errors.append("system_lang_code некорректен")
        if not timezone_name or len(timezone_name) > 64:
            errors.append("timezone некорректна")
        if name in COUNTRIES_MAP:
            errors.append("такое название GEO уже существует")
        if folder in COUNTRY_SESSION_FOLDERS.values():
            errors.append("такая папка GEO уже используется")
        if iso_code in _PHONE_REGION_LABELS:
            errors.append("такой ISO-код уже используется")
        if errors:
            CUSTOM_GEO_ERRORS.append(
                f"custom_geos.json: GEO #{index}: " + "; ".join(errors)
            )
            continue
        COUNTRIES_MAP[name] = {"id": "0", "code": phone_prefix}
        COUNTRY_SESSION_FOLDERS[name] = folder
        COUNTRY_CLIENT_LOCALES[name] = (lang_code, system_lang_code, timezone_name)
        _PHONE_REGION_LABELS[iso_code] = name
        COUNTRY_RULES.append((phone_prefix, name))
        registered.append(name)
    COUNTRY_RULES.sort(key=lambda item: len(item[0]), reverse=True)
    return registered


def load_custom_geos(path=None):
    source = Path(path or CUSTOM_GEOS_FILE)
    if not source.is_file():
        return []
    try:
        document = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        CUSTOM_GEO_ERRORS.append(f"custom_geos.json не прочитан: {exc}")
        return []
    entries = document.get("geos", []) if isinstance(document, dict) else document
    return register_custom_geos(entries)


CUSTOM_GEOS = load_custom_geos()

_CANADA_NANP_AREAS = {
    "204", "226", "236", "249", "250", "257", "263", "289", "306", "343",
    "354", "365", "367", "368", "382", "403", "416", "418", "428", "431",
    "437", "438", "450", "468", "474", "506", "514", "519", "548", "579",
    "581", "584", "587", "604", "613", "639", "647", "672", "683", "705",
    "709", "742", "753", "778", "780", "782", "807", "819", "825", "867",
    "873", "879", "902", "905",
}
_NON_US_NANP_AREAS = {
    "242", "246", "264", "268", "284", "340", "345", "441", "473", "649",
    "658", "664", "670", "671", "684", "721", "758", "767", "784", "787",
    "809", "829", "849", "868", "869", "876", "939",
}

def detect_country_by_phone(phone_str):
    clean = str(phone_str).strip()
    if not clean.startswith("+"):
        clean = "+" + clean
    if phonenumbers is not None:
        try:
            parsed = phonenumbers.parse(clean, None)
            region = phonenumbers.region_code_for_number(parsed)
            if region in _PHONE_REGION_LABELS:
                return _PHONE_REGION_LABELS[region]
            if region:
                return "🌐 Другое"
        except phonenumbers.NumberParseException:
            pass
    digits = "".join(char for char in clean if char.isdigit())
    if digits.startswith("1") and len(digits) >= 4:
        area = digits[1:4]
        if area in _CANADA_NANP_AREAS:
            return "🇨🇦 Канада"
        if area in _NON_US_NANP_AREAS:
            return "🌐 Другое"
    for prefix, name in COUNTRY_RULES:
        if clean.startswith(prefix):
            return name
    return "🌐 Другое"

def country_session_folder(country_name):
    return COUNTRY_SESSION_FOLDERS.get(str(country_name or "").strip(), "Other")

def normalize_session_reference(session_reference):
    """Return a safe relative Session path without the .session suffix."""
    raw = str(session_reference or "").strip().replace("\\", "/")
    if not raw:
        raise ValueError("Пустой путь Session")
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("Некорректный путь Session")
    if path.name.lower().endswith(".session"):
        path = path.with_suffix("")
    if not path.name:
        raise ValueError("Некорректное имя Session")
    return path.as_posix()

def session_base_path(session_reference, root=None):
    root_path = Path(root or SESSIONS_DIR).resolve()
    reference = normalize_session_reference(session_reference)
    candidate = (root_path / Path(*PurePosixPath(reference).parts)).resolve()
    try:
        candidate.relative_to(root_path)
    except ValueError as exc:
        raise ValueError("Путь Session выходит за пределы папки sessions") from exc
    return candidate

def session_artifact_paths(session_reference, root=None):
    base = session_base_path(session_reference, root=root)
    return [
        Path(f"{base}.session"),
        Path(f"{base}.session-journal"),
        Path(f"{base}.session-wal"),
        Path(f"{base}.session-shm"),
        Path(f"{base}.json"),
    ]

def session_reference_from_file(session_file, root=None):
    root_path = Path(root or SESSIONS_DIR).resolve()
    file_path = Path(session_file).resolve()
    if file_path.suffix.lower() != ".session":
        raise ValueError("Ожидается файл .session")
    try:
        relative = file_path.relative_to(root_path)
    except ValueError as exc:
        raise ValueError("Session находится за пределами папки sessions") from exc
    return normalize_session_reference(relative.with_suffix("").as_posix())

def canonical_session_reference(phone, country_name, suffix=""):
    digits = "".join(char for char in str(phone or "") if char.isdigit())
    if not 7 <= len(digits) <= 15:
        raise ValueError("Номер для имени Session не определён")
    safe_suffix = "".join(char for char in str(suffix or "") if char.isalnum())[:16]
    filename = f"account_{digits}" + (f"_{safe_suffix}" if safe_suffix else "")
    return normalize_session_reference(f"{country_session_folder(country_name)}/{filename}")

def normalize_profile_gender(value):
    raw = str(value or "").strip().lower()
    aliases = {
        "m": "male", "man": "male", "male": "male", "м": "male",
        "муж": "male", "мужской": "male",
        "f": "female", "woman": "female", "female": "female", "ж": "female",
        "жен": "female", "женский": "female",
        "unknown": "unknown", "не определён": "unknown", "не определен": "unknown",
    }
    return aliases.get(raw, "")


def choose_profile_gender(female_percent=50, rng=None):
    try:
        percent = min(100, max(0, int(female_percent)))
    except (TypeError, ValueError):
        percent = 50
    generator = rng or random
    return "female" if generator.randrange(100) < percent else "male"


def _profile_pack_directory(country_name, gender, root=None):
    pack_root = Path(root or PROFILE_PACKS_DIR)
    return pack_root / country_session_folder(country_name) / normalize_profile_gender(gender)


def profile_pack_paths(country_name, gender, root=None):
    directory = _profile_pack_directory(country_name, gender, root=root)
    return {
        "directory": directory,
        "first_names": directory / "first_names.txt",
        "last_names": directory / "last_names.txt",
        "bios": directory / "bios.txt",
        "username_templates": directory / "username_templates.txt",
    }


def load_profile_lines(path, limit=10000):
    source = Path(path)
    if not source.is_file():
        return []
    lines = []
    try:
        for raw_line in source.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#"):
                lines.append(line[:500])
                if len(lines) >= limit:
                    break
    except (OSError, UnicodeError):
        return []
    return lines


def get_profile_pack(country_name, gender, root=None):
    wanted_country = str(country_name or "").strip()
    wanted_gender = normalize_profile_gender(gender)
    if wanted_gender not in {"male", "female"}:
        wanted_gender = "male"
    country_pool = GEO_NAMES.get(wanted_country)
    allow_generic = wanted_country in {"", "🌐 Другое"}
    if allow_generic:
        country_pool = country_pool or GEO_NAMES["🌐 Другое"]
    builtin = (country_pool or {}).get(wanted_gender, {})
    paths = profile_pack_paths(wanted_country, wanted_gender, root=root)
    custom_first = load_profile_lines(paths["first_names"])
    custom_last = load_profile_lines(paths["last_names"])
    custom_bios = load_profile_lines(paths["bios"])
    custom_usernames = load_profile_lines(paths["username_templates"])
    first_names = custom_first or list(builtin.get("first", []))
    last_names = custom_last or list(builtin.get("last", []))
    username_templates = (
        custom_usernames
        or (list(DEFAULT_USERNAME_TEMPLATES) if allow_generic else [])
    )
    missing_fields = []
    for field, values in (
        ("first_names.txt", first_names),
        ("last_names.txt", last_names),
        ("bios.txt", custom_bios),
        ("username_templates.txt", username_templates),
    ):
        if not values:
            missing_fields.append(field)
    return {
        "country": wanted_country or "🌐 Другое",
        "gender": wanted_gender,
        "first": first_names,
        "last": last_names,
        "bios": custom_bios,
        "username_templates": username_templates,
        "custom": bool(custom_first or custom_last or custom_bios or custom_usernames),
        "ready": not missing_fields,
        "missing_fields": missing_fields,
        "paths": paths,
    }


def get_localized_name(country_name, gender=None, packs_root=None, rng=None):
    wanted_gender = normalize_profile_gender(gender)
    if wanted_gender not in {"male", "female"}:
        wanted_gender = choose_profile_gender(50, rng=rng)
    pool = get_profile_pack(country_name, wanted_gender, root=packs_root)
    if not pool["first"] or not pool["last"]:
        missing = ", ".join(pool.get("missing_fields", [])) or "имена и фамилии"
        raise ValueError(
            f"Профиль-пак для {pool['country']} / {wanted_gender} не готов: {missing}"
        )
    generator = rng or random
    return generator.choice(pool["first"]), generator.choice(pool["last"])


def infer_profile_gender(first_name, country_name="", packs_root=None):
    wanted = str(first_name or "").strip().casefold()
    if not wanted:
        return ""
    matches = set()
    countries = [str(country_name or "").strip()] if country_name else list(GEO_NAMES)
    for country in countries:
        for gender in ("male", "female"):
            pack = get_profile_pack(country, gender, root=packs_root)
            if wanted in {str(item).strip().casefold() for item in pack["first"]}:
                matches.add(gender)
    return next(iter(matches)) if len(matches) == 1 else ""


_CYRILLIC_TRANSLITERATION = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "ґ": "g", "д": "d",
    "е": "e", "ё": "e", "є": "ie", "ж": "zh", "з": "z", "и": "i",
    "і": "i", "ї": "i", "й": "i", "к": "k", "қ": "q", "л": "l",
    "м": "m", "н": "n", "ң": "n", "о": "o", "ө": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ұ": "u", "ү": "u",
    "ф": "f", "х": "kh", "һ": "h", "ц": "ts", "ч": "ch", "ш": "sh",
    "щ": "shch", "ы": "y", "э": "e", "ю": "iu", "я": "ia",
    "ь": "", "ъ": "", "ʼ": "", "’": "", "đ": "d", "Đ": "D",
})


def transliterate_username(value):
    lowered = str(value or "").strip().lower().translate(_CYRILLIC_TRANSLITERATION)
    ascii_text = unicodedata.normalize("NFKD", lowered).encode("ascii", "ignore").decode("ascii")
    ascii_text = re.sub(r"[^a-z0-9_]+", "_", ascii_text)
    return re.sub(r"_+", "_", ascii_text).strip("_")


def render_username_template(template, first_name, last_name, rng=None):
    generator = rng or random
    first = transliterate_username(first_name) or "user"
    last = transliterate_username(last_name)
    values = {
        "first": first,
        "last": last,
        "first_initial": first[:1],
        "last_initial": last[:1],
    }
    rendered = str(template or "{first}{rand4}")
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", value)
    for size in range(1, 7):
        token = "".join(generator.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=size))
        rendered = rendered.replace(f"{{rand{size}}}", token)
    rendered = transliterate_username(rendered)[:32]
    if not rendered or not rendered[0].isalpha():
        rendered = f"user_{rendered}"[:32]
    if len(rendered) < 5:
        rendered = (rendered + "_" + "".join(generator.choices("0123456789", k=5)))[:5]
    return rendered.rstrip("_")


def generate_username_candidates(first_name, last_name, templates=None, count=5, rng=None):
    source = [str(item) for item in (templates or DEFAULT_USERNAME_TEMPLATES) if str(item).strip()]
    if not source:
        source = list(DEFAULT_USERNAME_TEMPLATES)
    generator = rng or random
    candidates = []
    attempts = max(int(count or 1) * 3, len(source))
    for _ in range(attempts):
        candidate = render_username_template(generator.choice(source), first_name, last_name, rng=generator)
        if candidate not in candidates:
            candidates.append(candidate)
        if len(candidates) >= max(1, int(count or 1)):
            break
    return candidates


_AVATAR_SET_CACHE = {}
_AVATAR_SET_CACHE_TTL_SECONDS = 30.0
_AVATAR_SET_CACHE_MAX_ENTRIES = 512


def avatar_sets_for_profile(country_name, gender, avatars_root=None):
    # Lifecycle recomputation runs this for every account on every refresh; the
    # directory listing is the expensive part and changes only when the user
    # uploads files, so a short TTL is safe.
    root = Path(avatars_root or AVATARS_DIR)
    key = (
        str(root),
        normalize_profile_gender(gender),
        country_session_folder(country_name),
    )
    now = time.monotonic()
    cached = _AVATAR_SET_CACHE.get(key)
    if cached is not None and now - cached[0] < _AVATAR_SET_CACHE_TTL_SECONDS:
        return cached[1]
    result = _scan_avatar_sets(root, country_name, gender)
    if len(_AVATAR_SET_CACHE) >= _AVATAR_SET_CACHE_MAX_ENTRIES:
        _AVATAR_SET_CACHE.clear()
    _AVATAR_SET_CACHE[key] = (now, result)
    return result


def _scan_avatar_sets(root, country_name, gender):
    wanted_gender = normalize_profile_gender(gender)
    country_folder = country_session_folder(country_name)
    candidate_roots = []
    if wanted_gender in {"male", "female"}:
        candidate_roots.append(root / country_folder / wanted_gender)
    candidate_roots.append(root / country_folder / "unisex")
    for base in candidate_roots:
        if not base.is_dir():
            continue
        sets = []
        direct = sorted(
            item for item in base.iterdir()
            if item.is_file() and item.suffix.lower() in PROFILE_IMAGE_SUFFIXES
        )
        if direct:
            sets.append(direct)
        for child in sorted(item for item in base.iterdir() if item.is_dir()):
            images = sorted(
                item for item in child.iterdir()
                if item.is_file() and item.suffix.lower() in PROFILE_IMAGE_SUFFIXES
            )
            if images:
                sets.append(images)
        if sets:
            return sets, base
    return [], None


def select_profile_avatar_set(
    country_name, gender, count=1, avatars_root=None, rng=None, exclude_files=None
):
    """Return one random avatar; ``count`` remains only for old callers."""
    root = Path(avatars_root or AVATARS_DIR).resolve()
    sets, source = avatar_sets_for_profile(country_name, gender, avatars_root=root)
    if not sets:
        return [], ""
    generator = rng or random
    candidates = [path for avatar_set in sets for path in avatar_set]
    excluded = {
        str(item).replace("\\", "/").strip().casefold()
        for item in (exclude_files or []) if str(item).strip()
    }
    if excluded:
        available = []
        for path in candidates:
            try:
                relative = path.resolve().relative_to(root).as_posix().casefold()
            except (ValueError, OSError):
                continue
            if relative not in excluded:
                available.append(path)
        candidates = available
    if not candidates:
        return [], str(source)
    return [generator.choice(candidates)], str(source)

def normalize_client_type(value):
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "android": "telegram_android",
        "telegram": "telegram_android",
        "telegram_android": "telegram_android",
        "android_x": "telegram_android_x",
        "telegram_x": "telegram_android_x",
        "telegram_android_x": "telegram_android_x",
        "desktop": "telegram_desktop",
        "tdesktop": "telegram_desktop",
        "telegram_desktop": "telegram_desktop",
        "ios": "telegram_ios",
        "iphone": "telegram_ios",
        "telegram_ios": "telegram_ios",
    }
    return aliases.get(raw, raw or "telegram_android")


def client_type_from_api_id(api_id, fallback="telegram_android"):
    try:
        wanted = int(api_id)
    except (TypeError, ValueError):
        return normalize_client_type(fallback)
    for profile in BUILTIN_API_PROFILES:
        if int(profile["api_id"]) == wanted:
            return profile["client_type"]
    return normalize_client_type(fallback)


def api_profile_for_client(client_type, api_pools=None):
    wanted = normalize_client_type(client_type)
    pools = api_pools if isinstance(api_pools, list) else BUILTIN_API_PROFILES
    for profile in pools:
        if isinstance(profile, dict) and normalize_client_type(
            profile.get("client_type") or profile.get("platform")
        ) == wanted:
            try:
                api_id = int(str(profile.get("api_id", "0")).strip())
            except (TypeError, ValueError):
                continue
            api_hash = str(profile.get("api_hash", "")).strip()
            if api_id > 0 and api_hash:
                result = deepcopy(profile)
                result["api_id"] = api_id
                result["client_type"] = wanted
                return result
    for profile in BUILTIN_API_PROFILES:
        if profile["client_type"] == wanted:
            return deepcopy(profile)
    return deepcopy(BUILTIN_API_PROFILES[0])


def locale_for_country(country_name):
    lang_code, system_lang_code, timezone_name = COUNTRY_CLIENT_LOCALES.get(
        str(country_name or "").strip(), ("en", "en-US", "UTC")
    )
    try:
        offset = datetime.now(ZoneInfo(timezone_name)).utcoffset()
        offset_seconds = int(offset.total_seconds()) if offset else 0
    except Exception:
        timezone_name, offset_seconds = "UTC", 0
    return {
        "lang_code": lang_code,
        "system_lang_code": system_lang_code,
        "timezone_name": timezone_name,
        "timezone_offset_seconds": offset_seconds,
    }


def normalize_system_version(value, client_type):
    raw = str(value or "").strip()
    wanted = normalize_client_type(client_type)
    if wanted in {"telegram_android", "telegram_android_x"}:
        if re.fullmatch(r"\d{1,2}", raw):
            android_to_sdk = {
                "9": 28, "10": 29, "11": 30, "12": 31,
                "13": 33, "14": 34, "15": 35, "16": 36,
            }
            return f"SDK {android_to_sdk.get(raw, raw)}"
        sdk_match = re.search(r"(?:SDK\s*)?(\d{2})", raw, re.IGNORECASE)
        if sdk_match:
            return f"SDK {sdk_match.group(1)}"
    return raw


def client_profile_signature(profile):
    fields = (
        "client_type", "platform", "api_id", "device_model", "system_version",
        "app_version", "lang_code", "system_lang_code", "lang_pack",
        "device_class", "timezone_name", "timezone_offset_seconds",
    )
    payload = "\n".join(str(profile.get(field, "")) for field in fields)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def assess_client_profile(profile):
    errors, warnings = [], []
    if not isinstance(profile, dict):
        return ["профиль отсутствует"], []
    client_type = normalize_client_type(profile.get("client_type") or profile.get("platform"))
    try:
        api_id = int(str(profile.get("api_id", "0")).strip())
    except (TypeError, ValueError):
        api_id = 0
    api_hash = str(profile.get("api_hash", "")).strip()
    if api_id <= 0:
        errors.append("API ID не задан")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        errors.append("API Hash имеет неверный формат")
    canonical = next((item for item in BUILTIN_API_PROFILES if item["api_id"] == api_id), None)
    if canonical:
        if canonical["api_hash"].lower() != api_hash.lower():
            errors.append("API Hash не соответствует API ID")
        if canonical["client_type"] != client_type:
            warnings.append("тип клиента не соответствует API ID")
    expected_platform = {
        "telegram_android": "android", "telegram_android_x": "android",
        "telegram_desktop": "desktop", "telegram_ios": "ios",
    }.get(client_type)
    if expected_platform and str(profile.get("platform", "")).lower() != expected_platform:
        warnings.append("платформа не соответствует типу клиента")
    for field, label in (
        ("device_model", "модель устройства"),
        ("system_version", "версия системы"),
        ("app_version", "версия приложения"),
        ("lang_code", "язык приложения"),
        ("system_lang_code", "язык системы"),
    ):
        if not str(profile.get(field, "")).strip():
            errors.append(f"не задана {label}")
    if client_type in {"telegram_android", "telegram_android_x"} and not re.fullmatch(
        r"SDK\s+\d{2}", str(profile.get("system_version", "")).strip(), re.IGNORECASE
    ):
        warnings.append("версия Android должна быть в формате SDK")
    saved_signature = str(profile.get("signature", "") or "")
    if saved_signature and saved_signature != client_profile_signature(profile):
        warnings.append("параметры изменились после закрепления")
    return errors, warnings


def generate_client_profile(
    country_name="", client_type="telegram_android", api_pools=None, source="generated"
):
    wanted = normalize_client_type(client_type)
    candidates = [item for item in DEVICE_MODELS_POOL if item.get("client_type") == wanted]
    if not candidates:
        wanted = "telegram_android"
        candidates = [item for item in DEVICE_MODELS_POOL if item.get("client_type") == wanted]
    device = deepcopy(random.choice(candidates))
    api = api_profile_for_client(wanted, api_pools=api_pools)
    locale = locale_for_country(country_name)
    profile = {
        "schema_version": CLIENT_PROFILE_SCHEMA_VERSION,
        "profile_id": uuid.uuid4().hex[:16],
        "client_type": wanted,
        "platform": device.get("platform", api.get("platform", "android")),
        "api_id": int(api["api_id"]),
        "api_hash": str(api["api_hash"]),
        "name": api.get("name", "Telegram client"),
        "device_model": device["device_model"],
        "system_version": device["system_version"],
        "app_version": device["app_version"],
        "lang_pack": device.get("lang_pack") or api.get("lang_pack", ""),
        "device_class": int(device.get("device_class", 3)),
        **locale,
        "source": str(source or "generated"),
        "assigned_at": datetime.now().isoformat(timespec="seconds"),
        "locked": True,
    }
    profile["signature"] = client_profile_signature(profile)
    return profile


def client_profile_from_legacy(fingerprint, api_profile, country_name="", source="legacy"):
    fingerprint = fingerprint if isinstance(fingerprint, dict) else {}
    api_profile = api_profile if isinstance(api_profile, dict) else {}
    api_id = api_profile.get("api_id", "")
    client_type = normalize_client_type(
        api_profile.get("client_type")
        or fingerprint.get("client_type")
        or client_type_from_api_id(
            api_id, api_profile.get("platform") or fingerprint.get("platform")
        )
    )
    api = api_profile_for_client(client_type)
    try:
        numeric_api_id = int(str(api_id).strip())
    except (TypeError, ValueError):
        numeric_api_id = int(api["api_id"])
    provided_hash = str(api_profile.get("api_hash", "")).strip()
    canonical_for_id = next(
        (item for item in BUILTIN_API_PROFILES if int(item["api_id"]) == numeric_api_id), None
    )
    if canonical_for_id:
        provided_hash = canonical_for_id["api_hash"]
        client_type = canonical_for_id["client_type"]
        api = canonical_for_id
    elif numeric_api_id != int(api.get("api_id", 0)) and not provided_hash:
        # Для неизвестного пользовательского API нельзя подставлять Hash от
        # другого приложения: такой набор всё равно не пройдёт авторизацию.
        provided_hash = ""
    locale = locale_for_country(country_name)
    fallback = generate_client_profile(country_name, client_type, source=source)
    try:
        device_class = int(fingerprint.get("device_class", fallback.get("device_class", 3)) or 0)
    except (TypeError, ValueError):
        device_class = int(fallback.get("device_class", 3))
    profile = {
        **fallback,
        "client_type": client_type,
        "platform": str(
            fingerprint.get("platform")
            or api_profile.get("platform")
            or api.get("platform", "android")
        ).lower(),
        "api_id": numeric_api_id,
        "api_hash": (
            provided_hash
            if numeric_api_id != int(api.get("api_id", 0))
            else provided_hash or str(api.get("api_hash", ""))
        ),
        "name": api_profile.get("name") or api.get("name", "Imported client"),
        "device_model": fingerprint.get("device_model") or fallback["device_model"],
        "system_version": normalize_system_version(
            fingerprint.get("system_version") or fallback["system_version"], client_type
        ),
        "app_version": fingerprint.get("app_version") or fallback["app_version"],
        "lang_code": fingerprint.get("lang_code") or locale["lang_code"],
        "system_lang_code": fingerprint.get("system_lang_code") or locale["system_lang_code"],
        "lang_pack": fingerprint.get("lang_pack") or api.get(
            "lang_pack", fallback.get("lang_pack", "")
        ),
        "device_class": device_class,
        "source": str(source or "legacy"),
    }
    profile["signature"] = client_profile_signature(profile)
    return profile


def client_profile_from_metadata(data, country_name=""):
    if not isinstance(data, dict):
        return None
    existing = data.get("client_profile")
    if isinstance(existing, dict):
        profile = deepcopy(existing)
        profile["client_type"] = normalize_client_type(
            profile.get("client_type") or profile.get("platform")
        )
        profile["system_version"] = normalize_system_version(
            profile.get("system_version"), profile["client_type"]
        )
        profile.setdefault("schema_version", CLIENT_PROFILE_SCHEMA_VERSION)
        profile.setdefault("source", "sidecar_json")
        profile.setdefault("locked", True)
        profile["signature"] = client_profile_signature(profile)
        return profile
    api = data.get("api") if isinstance(data.get("api"), dict) else data
    device = data.get("device") if isinstance(data.get("device"), dict) else data
    api_profile = {
        "api_id": api.get("api_id") or api.get("app_id"),
        "api_hash": api.get("api_hash") or api.get("app_hash"),
        "platform": api.get("platform") or data.get("platform"),
        "client_type": api.get("client_type") or data.get("client_type"),
        "name": api.get("name") or api.get("app_name"),
    }
    fingerprint = {
        "client_type": api_profile.get("client_type"),
        "platform": api_profile.get("platform"),
        "device_model": device.get("device_model") or device.get("device"),
        "system_version": device.get("system_version") or device.get("sdk"),
        "app_version": device.get("app_version"),
        "lang_code": device.get("lang_code") or data.get("lang_code"),
        "system_lang_code": device.get("system_lang_code") or data.get("system_lang_code"),
        "lang_pack": device.get("lang_pack") or data.get("lang_pack"),
        "device_class": device.get("device_class", data.get("device_class", 3)),
    }
    if not api_profile.get("api_id") and not fingerprint.get("device_model"):
        return None
    return client_profile_from_legacy(
        fingerprint, api_profile, country_name=country_name, source="sidecar_json"
    )


def fingerprint_from_client_profile(profile):
    return {
        key: profile.get(key, "") for key in (
            "client_type", "platform", "device_model", "system_version",
            "app_version", "lang_code", "system_lang_code", "lang_pack", "device_class",
            "timezone_name", "timezone_offset_seconds",
        )
    }


def api_from_client_profile(profile):
    return {
        key: profile.get(key, "") for key in (
            "client_type", "platform", "api_id", "api_hash", "name", "lang_pack",
        )
    }


def generate_random_fingerprint(country_name="", client_type="telegram_android"):
    return fingerprint_from_client_profile(
        generate_client_profile(country_name=country_name, client_type=client_type)
    )

def load_and_merge_config():
    cfg = deepcopy(DEFAULT_CONFIG)
    saved = {}
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if not isinstance(saved, dict):
                    raise ValueError("корневой элемент должен быть объектом")
                cfg.update(saved)
        except Exception as exc:
            raise RuntimeError(
                f"Файл config.json повреждён или недоступен: {exc}. "
                "Программа не будет перезаписывать его пустой конфигурацией."
            ) from exc

    # v15.23: исправленный Windows/HiDPI-визуал. В v15.22 значение 100%
    # ошибочно заменяло нативный DPI Tk и делало интерфейс слишком мелким.
    try:
        visual_schema = int(saved.get("ui_visual_schema_version", 0) or 0)
    except (TypeError, ValueError):
        visual_schema = 0
    if visual_schema < 2:
        cfg["ui_font_size"] = 11
        cfg["ui_scale_percent"] = 100
    cfg["ui_visual_schema_version"] = 2
    cfg["ui_minimize_to_tray_on_close"] = bool(
        cfg.get("ui_minimize_to_tray_on_close", True)
    )
    cfg["maintenance_mode"] = bool(cfg.get("maintenance_mode", False))
    cfg["desktop_notifications_enabled"] = bool(
        cfg.get("desktop_notifications_enabled", True)
    )
    level = str(cfg.get("desktop_notification_min_level", "info") or "info").lower()
    cfg["desktop_notification_min_level"] = level if level in {"info", "warning", "error"} else "info"
    cfg["connectivity_watch_enabled"] = bool(
        cfg.get("connectivity_watch_enabled", True)
    )
    cfg["state_snapshots_enabled"] = bool(
        cfg.get("state_snapshots_enabled", True)
    )
    cfg["windows_autostart_enabled"] = bool(
        cfg.get("windows_autostart_enabled", False)
    )
    cfg["autopilot_proxy_health_enabled"] = bool(
        cfg.get("autopilot_proxy_health_enabled", True)
    )
    cfg["autopilot_system_check_enabled"] = bool(
        cfg.get("autopilot_system_check_enabled", True)
    )
    for key, default, minimum, maximum in (
        ("connectivity_watch_interval_seconds", 30, 10, 600),
        ("autopilot_task_watchdog_seconds", 900, 60, 7200),
        ("problem_center_refresh_seconds", 5, 2, 60),
        ("state_snapshot_interval_hours", 6, 1, 168),
        ("state_snapshot_retention_count", 10, 2, 50),
        ("graceful_update_wait_seconds", 60, 10, 300),
        ("autopilot_proxy_health_interval_minutes", 15, 2, 1440),
        ("autopilot_proxy_health_batch_size", 4, 1, 50),
        ("autopilot_proxy_recovery_accounts_per_run", 8, 1, 100),
        ("autopilot_system_check_interval_minutes", 20, 5, 1440),
        ("runtime_metrics_retention_days", 14, 1, 365),
        ("runtime_metrics_max_records", 20000, 1000, 200000),
    ):
        try:
            cfg[key] = max(minimum, min(maximum, int(float(cfg.get(key, default) or default))))
        except (TypeError, ValueError):
            cfg[key] = default

    # v15.16: старое значение 2–10 не должно возвращать загрузку нескольких
    # фотографий после обновления с сохранённым config.json.
    cfg["profile_photos_per_account"] = 1

    # v15.21: BIO всегда берётся из строгого профиль-пака страны и пола.
    # Устаревший общий Spintax удаляется из сохранённой конфигурации.
    cfg.pop("ap_default_bio", None)

    # v15.23: локальная защита запуска. Пароль никогда не хранится открытым текстом.
    legacy_app_lock_password = saved.get("app_lock_password")
    if legacy_app_lock_password and not saved.get("app_lock_password_hash"):
        salt_hex, password_hash = hash_app_lock_password(str(legacy_app_lock_password))
        cfg["app_lock_password_salt"] = salt_hex
        cfg["app_lock_password_hash"] = password_hash
    cfg.pop("app_lock_password", None)
    if not str(cfg.get("app_lock_password_salt", "")).strip() or not str(
        cfg.get("app_lock_password_hash", "")
    ).strip():
        cfg["app_lock_password_salt"] = _APP_LOCK_DEFAULT_SALT
        cfg["app_lock_password_hash"] = _APP_LOCK_DEFAULT_HASH
    cfg["app_lock_enabled"] = bool(cfg.get("app_lock_enabled", True))

    # В v13 оформление начиналось сразу после отлежки. Для старой базы
    # сохраняем тот же срок, пока пользователь сам не задаст отдельный день.
    if "ap_profile_days" not in saved:
        try:
            cfg["ap_profile_days"] = max(0, int(cfg.get("ap_incubation_days", 3)))
        except (TypeError, ValueError):
            cfg["ap_profile_days"] = 3

    # v15.22+: очередь контактов полностью управляется из общих настроек.
    # Отдельного ручного выбора аккаунтов больше нет: при включённой функции
    # участвуют все активные валидные аккаунты. Цели хранятся единым списком.
    cfg["contact_queue_all_active_accounts"] = True
    raw_contact_targets = cfg.get("contact_queue_targets", [])
    if isinstance(raw_contact_targets, str):
        raw_contact_targets = raw_contact_targets.replace(",", "\n").splitlines()
    if not isinstance(raw_contact_targets, (list, tuple, set)):
        raw_contact_targets = []
    cfg["contact_queue_targets"] = list(dict.fromkeys(
        str(item).strip() for item in raw_contact_targets if str(item).strip()
    ))

    # v15.33: контакты строятся только как взаимные пары между активными
    # аккаунтами менеджера. Старый внешний список целей больше не является
    # источником автоматических операций.
    cfg["contact_queue_mode"] = "mutual_managed"
    cfg["contact_queue_targets"] = []
    cfg["ai_contacts_only"] = True
    cfg.pop("ai_allowed_contacts", None)

    # v15.38: cost-aware AI routing. Existing custom API settings are preserved,
    # while new installations default to an explicit free/local/cheap cascade.
    mode = str(cfg.get("ai_provider_mode", "auto") or "auto").strip().lower()
    cfg["ai_provider_mode"] = mode if mode in {"auto", "custom"} else "auto"
    cfg["ai_free_openrouter_enabled"] = bool(cfg.get("ai_free_openrouter_enabled", True))
    cfg["ai_local_enabled"] = bool(cfg.get("ai_local_enabled", False))
    cfg["ai_paid_fallback_enabled"] = bool(cfg.get("ai_paid_fallback_enabled", False))
    if "ai_openrouter_api_key" not in saved:
        legacy_url = str(saved.get("ai_api_url", "") or "").lower()
        if "openrouter.ai" in legacy_url:
            cfg["ai_openrouter_api_key"] = str(saved.get("ai_api_key", "") or "")
    for key, default in (
        ("ai_openrouter_url", "https://openrouter.ai/api/v1/chat/completions"),
        ("ai_openrouter_free_model", "openrouter/free"),
        ("ai_local_url", "http://127.0.0.1:11434/v1/chat/completions"),
        ("ai_local_model", "qwen3:4b"),
        ("ai_paid_api_url", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"),
        ("ai_paid_model", "gemini-2.5-flash-lite"),
    ):
        if not str(cfg.get(key, "") or "").strip():
            cfg[key] = default
    try:
        cfg["ai_max_output_tokens"] = max(16, min(512, int(cfg.get("ai_max_output_tokens", 80) or 80)))
    except (TypeError, ValueError):
        cfg["ai_max_output_tokens"] = 80
    try:
        cfg["ai_request_timeout_seconds"] = max(3, min(120, int(cfg.get("ai_request_timeout_seconds", 20) or 20)))
    except (TypeError, ValueError):
        cfg["ai_request_timeout_seconds"] = 20
    try:
        cfg["ai_local_timeout_seconds"] = max(2, min(30, int(cfg.get("ai_local_timeout_seconds", 8) or 8)))
    except (TypeError, ValueError):
        cfg["ai_local_timeout_seconds"] = 8
    for key, default in (
        ("ai_paid_input_price_per_million", 0.10),
        ("ai_paid_output_price_per_million", 0.40),
        ("ai_monthly_budget_usd", 3.0),
        ("ai_custom_input_price_per_million", 0.0),
        ("ai_custom_output_price_per_million", 0.0),
    ):
        try:
            cfg[key] = max(0.0, float(str(cfg.get(key, default)).replace(",", ".")))
        except (TypeError, ValueError):
            cfg[key] = default

    cfg["ai_typing_enabled"] = bool(cfg.get("ai_typing_enabled", True))
    for key, default, minimum in (
        ("ai_typing_read_delay_min", 1, 0),
        ("ai_typing_read_delay_max", 3, 0),
        ("ai_typing_chars_per_second", 7, 1),
        ("ai_typing_min_seconds", 2, 0),
        ("ai_typing_max_seconds", 10, 0),
    ):
        try:
            raw = cfg.get(key, default)
            cfg[key] = max(minimum, int(raw))
        except (TypeError, ValueError):
            cfg[key] = default
    cfg["ai_typing_read_delay_max"] = max(
        cfg["ai_typing_read_delay_min"], cfg["ai_typing_read_delay_max"]
    )
    cfg["ai_typing_max_seconds"] = max(
        cfg["ai_typing_min_seconds"], cfg["ai_typing_max_seconds"]
    )

    # Group join stage and editable timing values.
    cfg["autopilot_resume_after_restart"] = bool(cfg.get("autopilot_resume_after_restart", True))
    cfg["autopilot_desired_running"] = bool(cfg.get("autopilot_desired_running", False))
    cfg["account_sheet_sync_enabled"] = bool(cfg.get("account_sheet_sync_enabled", True))
    cfg["account_sheet_live_sync_enabled"] = bool(cfg.get("account_sheet_live_sync_enabled", True))
    cfg["account_sheet_include_passwords"] = bool(cfg.get("account_sheet_include_passwords", False))
    try:
        cfg["account_sheet_live_sync_delay_seconds"] = max(
            1, min(60, int(float(cfg.get("account_sheet_live_sync_delay_seconds", 3) or 3)))
        )
    except (TypeError, ValueError):
        cfg["account_sheet_live_sync_delay_seconds"] = 3
    cfg["account_sheet_excel_enabled"] = bool(cfg.get("account_sheet_excel_enabled", False))
    cfg["account_sheet_google_enabled"] = bool(cfg.get("account_sheet_google_enabled", False))
    try:
        cfg["account_sheet_sync_interval_minutes"] = max(1, min(1440, int(cfg.get("account_sheet_sync_interval_minutes", 5) or 5)))
    except (TypeError, ValueError):
        cfg["account_sheet_sync_interval_minutes"] = 5
    for key, default in (
        ("account_sheet_excel_path", ""),
        ("account_sheet_excel_sheet_name", "Аккаунты"),
        ("account_sheet_google_credentials_path", ""),
        ("account_sheet_google_url", ""),
        ("account_sheet_google_worksheet", "Аккаунты"),
    ):
        cfg[key] = str(cfg.get(key, default) or default).strip()
    cfg["group_join_enabled"] = bool(cfg.get("group_join_enabled", False))
    for key, default in (
        ("group_join_start_days", 7),
        ("group_join_delay_min_seconds", 2700),
        ("group_join_delay_max_seconds", 7200),
        ("group_join_global_delay_seconds", 0),
        ("group_join_already_pause_seconds", 0),
        ("group_join_request_pause_seconds", 0),
        ("group_join_error_pause_seconds", 60),
        ("group_join_approval_retry_seconds", 21600),
        ("group_join_error_retry_seconds", 1800),
        ("group_join_floodwait_extra_seconds", 0),
        ("session_guard_delay_days", 3),
        ("session_guard_check_interval_hours", 12),
        ("session_guard_protected_check_interval_minutes", 15),
        ("session_guard_error_retry_minutes", 30),
        ("session_guard_auto_prompt_cooldown_hours", 6),
        ("ap_twofa_retry_minutes", 30),
        ("presence_online_seconds", 5),
        ("autopilot_scheduler_tick_seconds", 5),
        ("autopilot_session_cooldown_min_seconds", 2),
        ("autopilot_session_cooldown_max_seconds", 5),
        ("autopilot_startup_delay_seconds", 20),
        ("autopilot_schedule_spread_seconds", 60),
        ("autopilot_priority_aging_minutes", 15),
        ("autopilot_priority_aging_max_boost", 15),
        ("autopilot_worker_shutdown_timeout_seconds", 30),
    ):
        try:
            cfg[key] = max(0.0, float(cfg.get(key, default)))
        except (TypeError, ValueError):
            cfg[key] = float(default)
    cfg["autopilot_session_cooldown_min_seconds"] = min(
        10.0, cfg["autopilot_session_cooldown_min_seconds"]
    )
    cfg["autopilot_session_cooldown_max_seconds"] = min(
        10.0, max(
            cfg["autopilot_session_cooldown_min_seconds"],
            cfg["autopilot_session_cooldown_max_seconds"],
        )
    )
    cfg["autopilot_startup_delay_seconds"] = min(
        600.0, cfg["autopilot_startup_delay_seconds"]
    )
    cfg["autopilot_schedule_spread_seconds"] = min(
        3600.0, cfg["autopilot_schedule_spread_seconds"]
    )
    cfg["autopilot_priority_aging_minutes"] = min(
        240.0, cfg["autopilot_priority_aging_minutes"]
    )
    cfg["autopilot_priority_aging_max_boost"] = min(
        30.0, cfg["autopilot_priority_aging_max_boost"]
    )
    cfg["autopilot_worker_shutdown_timeout_seconds"] = min(
        300.0, cfg["autopilot_worker_shutdown_timeout_seconds"]
    )
    for key, default in (
        ("group_join_daily_min", 1),
        ("group_join_daily_max", 3),
        ("group_join_max_attempts_per_day", 5),
        ("group_join_max_accounts_per_group", 3),
        ("group_join_max_parallel", 3),
        ("group_join_discover_min_members", 100),
        ("group_join_discover_max_members", 0),
        ("group_join_discover_cooldown_minutes", 360),
    ):
        try:
            cfg[key] = max(0, int(cfg.get(key, default)))
        except (TypeError, ValueError):
            cfg[key] = int(default)
    cfg["group_join_daily_max"] = max(cfg["group_join_daily_min"], cfg["group_join_daily_max"])
    cfg["group_join_delay_max_seconds"] = max(cfg["group_join_delay_min_seconds"], cfg["group_join_delay_max_seconds"])
    raw_group_targets = cfg.get("group_join_targets", [])
    if not isinstance(raw_group_targets, list):
        raw_group_targets = []
    cfg["group_join_targets"] = list(dict.fromkeys(str(x).strip() for x in raw_group_targets if str(x).strip()))
    # Self-discovery of groups: the account searches Telegram and joins what it
    # finds. Manual list always wins; cooldown below 60 minutes is never allowed.
    cfg["group_join_discover_enabled"] = bool(cfg.get("group_join_discover_enabled", False))
    raw_discover_queries = cfg.get("group_join_discover_queries", [])
    if isinstance(raw_discover_queries, str):
        raw_discover_queries = re.split(r"[,\n;]+", raw_discover_queries)
    if not isinstance(raw_discover_queries, (list, tuple)):
        raw_discover_queries = []
    cfg["group_join_discover_queries"] = list(
        dict.fromkeys(str(x).strip() for x in raw_discover_queries if str(x).strip())
    )[:20]
    cfg["group_join_discover_cooldown_minutes"] = max(60, cfg["group_join_discover_cooldown_minutes"])
    if (
        cfg["group_join_discover_max_members"]
        and cfg["group_join_discover_max_members"] < cfg["group_join_discover_min_members"]
    ):
        cfg["group_join_discover_max_members"] = 0

    # Passive group-reading stage. It never sends messages/reactions. Optionally
    # it acknowledges the newest fetched message as read; Telegram applies this as max_id.
    cfg["group_read_enabled"] = bool(cfg.get("group_read_enabled", False))
    cfg["group_read_mark_read"] = bool(cfg.get("group_read_mark_read", True))
    cfg["group_read_prioritize_unread"] = bool(cfg.get("group_read_prioritize_unread", True))
    cfg["group_read_skip_without_new"] = bool(cfg.get("group_read_skip_without_new", True))
    cfg["group_read_dynamic_view_enabled"] = bool(cfg.get("group_read_dynamic_view_enabled", True))
    for key, default in (
        ("group_read_first_delay_seconds", 300),
        ("group_read_view_min_seconds", 5),
        ("group_read_view_max_seconds", 30),
        ("group_read_view_base_seconds", 2),
        ("group_read_chars_per_second", 18),
        ("group_read_media_extra_seconds", 3),
        ("group_read_delay_min_seconds", 1800),
        ("group_read_delay_max_seconds", 5400),
        ("group_read_global_delay_seconds", 0),
        ("group_read_error_retry_seconds", 1800),
        ("group_read_no_new_retry_seconds", 600),
        ("group_read_floodwait_extra_seconds", 0),
    ):
        try:
            cfg[key] = max(0.0, float(cfg.get(key, default)))
        except (TypeError, ValueError):
            cfg[key] = float(default)
    for key, default in (
        ("group_read_daily_min", 1),
        ("group_read_daily_max", 3),
        ("group_read_messages_min", 5),
        ("group_read_messages_max", 15),
        ("group_read_max_parallel", 3),
    ):
        try:
            cfg[key] = max(0, int(cfg.get(key, default)))
        except (TypeError, ValueError):
            cfg[key] = int(default)
    cfg["group_read_daily_max"] = max(cfg["group_read_daily_min"], cfg["group_read_daily_max"])
    cfg["group_read_messages_max"] = max(cfg["group_read_messages_min"], cfg["group_read_messages_max"])
    cfg["group_read_view_max_seconds"] = max(
        cfg["group_read_view_min_seconds"], cfg["group_read_view_max_seconds"]
    )
    if cfg["group_read_chars_per_second"] <= 0:
        cfg["group_read_chars_per_second"] = 18.0
    cfg["group_read_delay_max_seconds"] = max(
        cfg["group_read_delay_min_seconds"], cfg["group_read_delay_max_seconds"]
    )

    # Managed AI↔AI dialogs between mutual managed contacts.
    # Disabled by default so installing the update never starts paid AI traffic unexpectedly.
    cfg["ai_managed_dialogs_enabled"] = bool(cfg.get("ai_managed_dialogs_enabled", False))
    for key, default, minimum in (
        ("ai_managed_start_days", 7, 0),
        ("ai_managed_daily_min", 30, 1),
        ("ai_managed_daily_max", 40, 1),
        ("ai_managed_dialog_turns_min", 4, 2),
        ("ai_managed_dialog_turns_max", 8, 2),
        ("ai_managed_pair_cooldown_min_minutes", 20, 0),
        ("ai_managed_pair_cooldown_max_minutes", 60, 0),
        ("ai_managed_starter_tick_seconds", 10, 2),
        ("ai_managed_max_active_pairs", 5, 1),
    ):
        try:
            cfg[key] = max(minimum, int(cfg.get(key, default) or default))
        except (TypeError, ValueError):
            cfg[key] = default
    cfg["ai_managed_daily_max"] = max(cfg["ai_managed_daily_min"], cfg["ai_managed_daily_max"])
    cfg["ai_managed_dialog_turns_max"] = max(cfg["ai_managed_dialog_turns_min"], cfg["ai_managed_dialog_turns_max"])
    cfg["ai_managed_pair_cooldown_max_minutes"] = max(
        cfg["ai_managed_pair_cooldown_min_minutes"], cfg["ai_managed_pair_cooldown_max_minutes"]
    )

    # Старые fixed-limit/fixed-delay значения мигрируются в диапазоны один раз.
    if "contact_queue_daily_min" not in saved:
        legacy_limit = saved.get("contact_queue_daily_limit", cfg.get("contact_queue_daily_min", 1))
        try:
            cfg["contact_queue_daily_min"] = max(1, int(legacy_limit))
        except (TypeError, ValueError):
            cfg["contact_queue_daily_min"] = 1
    if "contact_queue_daily_max" not in saved:
        legacy_limit = saved.get("contact_queue_daily_limit", cfg.get("contact_queue_daily_max", 3))
        try:
            cfg["contact_queue_daily_max"] = max(cfg["contact_queue_daily_min"], int(legacy_limit))
        except (TypeError, ValueError):
            cfg["contact_queue_daily_max"] = max(cfg["contact_queue_daily_min"], 3)
    if "contact_queue_delay_min_seconds" not in saved:
        try:
            cfg["contact_queue_delay_min_seconds"] = max(0.0, float(saved.get("contact_queue_delay_seconds", 1800)))
        except (TypeError, ValueError):
            cfg["contact_queue_delay_min_seconds"] = 1800.0
    if "contact_queue_delay_max_seconds" not in saved:
        try:
            cfg["contact_queue_delay_max_seconds"] = max(
                cfg["contact_queue_delay_min_seconds"],
                float(saved.get("contact_queue_delay_seconds", 5400)),
            )
        except (TypeError, ValueError):
            cfg["contact_queue_delay_max_seconds"] = max(cfg["contact_queue_delay_min_seconds"], 5400.0)

    legacy_api_pool = any(
        isinstance(item, dict)
        and re.fullmatch(r"(?:Android|iOS) API #\d+", str(item.get("name", "")))
        for item in cfg.get("api_pools", [])
    )
    try:
        api_pool_schema = int(cfg.get("api_pool_schema_version", 0) or 0)
    except (TypeError, ValueError):
        api_pool_schema = 0
    if legacy_api_pool or api_pool_schema < API_POOL_SCHEMA_VERSION:
        cfg["api_pools"] = deepcopy(BUILTIN_API_PROFILES)
        cfg["api_pool_schema_version"] = API_POOL_SCHEMA_VERSION
    if not isinstance(cfg.get("api_pools"), list) or not cfg["api_pools"]:
        cfg["api_pools"] = deepcopy(BUILTIN_API_PROFILES)
    cfg["default_client_type"] = normalize_client_type(cfg.get("default_client_type"))
    if cfg["default_client_type"] not in {"telegram_android", "telegram_android_x"}:
        cfg["default_client_type"] = "telegram_android"

    if not isinstance(cfg.get("accounts"), list):
        raise RuntimeError("В config.json поле accounts должно быть списком.")
    if not isinstance(cfg.get("proxies"), list):
        raise RuntimeError("В config.json поле proxies должно быть списком.")
    cfg["accounts"] = [item for item in cfg["accounts"] if isinstance(item, dict)]
    cfg["proxies"] = [item for item in cfg["proxies"] if isinstance(item, dict)]

    def config_int(name, default, minimum):
        try:
            value = cfg.get(name, default)
            return max(minimum, int(default if value is None or value == "" else value))
        except (TypeError, ValueError):
            return max(minimum, int(default))

    seen_proxy_ids = set()
    for proxy in cfg["proxies"]:
        proxy_id = str(proxy.get("id", "")).strip()
        if not proxy_id or proxy_id in seen_proxy_ids:
            proxy_id = uuid.uuid4().hex[:8]
            proxy["id"] = proxy_id
        seen_proxy_ids.add(proxy_id)
        proxy.setdefault("name", "")
        proxy.setdefault("enabled", True)
        proxy.setdefault(
            "sticky_minutes",
            config_int("proxy_default_sticky_minutes", 30, 0)
        )
        proxy.setdefault(
            "max_parallel",
            config_int("proxy_default_max_parallel", 1, 1)
        )
        proxy.setdefault(
            "max_accounts",
            config_int("proxy_default_max_accounts", 1, 1)
        )
        route_mode = str(proxy.get("account_route_mode", "") or "").strip().lower()
        if route_mode not in {"exclusive", "sticky_gateway"}:
            route_mode = (
                "sticky_gateway"
                if "{session}" in str(proxy.get("sticky_route_template", "") or "")
                else "exclusive"
            )
        proxy["account_route_mode"] = route_mode
        proxy.setdefault("sticky_route_template", "")
        proxy.setdefault("sticky_rotation_url_template", "")
        if route_mode == "exclusive":
            # Один обычный endpoint нельзя безопасно делить между несколькими
            # постоянными Telegram Session.
            proxy["max_accounts"] = 1
        proxy.setdefault("status", "Не проверен")
        proxy.setdefault("last_error", "")
        proxy.setdefault("last_check_at", "")
        proxy.setdefault("last_latency_ms", 0)
        proxy.setdefault("last_ip", "")
        proxy.setdefault("last_country", "")
        proxy.setdefault("last_rotation_at", "")
        proxy.setdefault("next_rotation_at", "")
        proxy.setdefault("geo_verified", False)
        proxy.setdefault("geo_mismatch", False)
        proxy.setdefault("observed_country_code", "")
        proxy.setdefault("last_region", "")
        proxy.setdefault("assignment_eligible", bool(proxy.get("enabled", True)))
        if not isinstance(proxy.get("events"), list):
            proxy["events"] = []

    if cfg.get("ai_model") == "llama3-8b-8192":
        cfg["ai_model"] = "openai/gpt-oss-20b"

    for obsolete_key in (
        "ap_delay_min", "ap_delay_max", "ap_sleep_min", "ap_sleep_max",
        "ap_night_start", "ap_night_end", "ap_rotation_interval",
        "ap_p2p_days", "ap_p2p_chance", "ap_p2p_message", "ap_warmup_days",
        "ap_incubation_enabled", "ap_incubation_days", "safe_mode_cycle_seconds",
        "contact_queue_daily_limit", "contact_queue_delay_seconds",
        "api_id", "api_hash", "sms_api_key", "sms_service_url",
        "rotation_url", "default_proxies", "proxy_expiry_date",
        "scenarios_directory", "telegram_api"
    ):
        cfg.pop(obsolete_key, None)

    seen_account_ids = set()
    for account in cfg.get("accounts", []):
        account_id = str(account.get("id", "")).strip()
        if not account_id or account_id in seen_account_ids:
            account_id = str(uuid.uuid4())
            account["id"] = account_id
        seen_account_ids.add(account_id)
        known_password = bool(account.get("twoFA"))
        account.setdefault(
            "added_at",
            account.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )
        # Единый реальный возраст аккаунта. Epoch не зависит от того, была ли
        # программа запущена: после выключения ПК возраст продолжает идти.
        try:
            age_epoch = float(account.get("age_started_epoch", 0) or 0)
        except (TypeError, ValueError):
            age_epoch = 0.0
        if age_epoch <= 0:
            try:
                age_epoch = datetime.strptime(
                    str(account.get("added_at") or account.get("created_at")),
                    "%Y-%m-%d %H:%M:%S",
                ).timestamp()
            except (TypeError, ValueError):
                age_epoch = datetime.now().timestamp()
        if age_epoch > datetime.now().timestamp() + 300:
            age_epoch = datetime.now().timestamp()
        account["age_started_epoch"] = age_epoch
        account.setdefault("twofa_password_known", known_password)
        if "twofa_status" not in account:
            account["twofa_status"] = "enabled" if account.get("is_2fa_set") else "unknown"
        # Старые версии считали пароль подтверждённым только по совпадению строки
        # в config.json. Это небезопасно: факт наличия 2FA не доказывает пароль.
        if not account.get("twofa_managed_verified", False):
            account["twofa_managed"] = False
        account.setdefault("twofa_managed_verified", False)
        account.setdefault("proxy_required", bool(account.get("proxy")))
        account.setdefault("last_proxy_error", "")
        account.setdefault("last_proxy_observation_error", "")
        account.setdefault("last_proxy_connected_at", "")
        account.setdefault("proxy_route_session", "")
        account.setdefault("proxy_route_generation", 0)
        account.setdefault("proxy_route_status", "unverified")
        account.setdefault("proxy_route_error", "")
        account.setdefault("proxy_route_signature", "")
        account.setdefault("proxy_exit_ip", "")
        account.setdefault("proxy_exit_country", "")
        account.setdefault("proxy_exit_country_code", "")
        account.setdefault("proxy_exit_region", "")
        account.setdefault("proxy_exit_verified_at", "")
        account.setdefault("proxy_exit_verified_epoch", 0)
        account.setdefault("proxy_route_rotated_at", "")
        account.setdefault("client_profile", {})
        account.setdefault("client_profile_status", "unassigned")
        account.setdefault("client_profile_error", "")
        account.setdefault("client_profile_signature", "")
        account.setdefault("client_profile_locked", False)
        account.setdefault("folder", "active")
        if account.get("folder") not in {
            "active", "temporary_restricted", "permanent_restricted", "archive", "deleted"
        }:
            account["folder"] = "active"
        account.setdefault("operator_state", "active")
        if account.get("operator_state") not in {"active", "frozen", "banned", "spam", "other"}:
            account["operator_state"] = "other"
        account.setdefault("restriction_state", "none")
        account.setdefault("last_error_category", "")
        account.setdefault("spam_bot_status", "not_checked")
        account.setdefault("spam_bot_checked_at", "")
        account.setdefault("spam_bot_checked_epoch", 0)
        account.setdefault("spam_bot_summary", "")
        account.setdefault("spam_bot_clear_streak", 0)
        account.setdefault("telegram_restricted", False)
        account.setdefault("telegram_restriction_clear_streak", 0)
        account.setdefault("telegram_restriction_reasons", [])
        if not isinstance(account.get("telegram_restriction_reasons"), list):
            account["telegram_restriction_reasons"] = []
        account.setdefault("health_score", 0)
        account.setdefault("health_level", "critical")
        account.setdefault("health_label", "Критично")
        account.setdefault("health_reasons", [])
        if not isinstance(account.get("health_reasons"), list):
            account["health_reasons"] = []
        account.setdefault("health_updated_at", "")
        account.setdefault("exported", False)
        account.setdefault("exported_at", "")
        account.setdefault("exported_epoch", 0)
        account.setdefault("exported_format", "")
        account.setdefault("export_batch_id", "")
        account.setdefault("export_country", "")
        account.setdefault("export_count", 0)
        account.setdefault("last_export_attempt_at", "")
        account.setdefault("last_export_attempt_status", "")
        account.setdefault("last_export_components", [])
        if not isinstance(account.get("last_export_components"), list):
            account["last_export_components"] = []
        account.setdefault("adaptation_status", "not_started")
        account.setdefault("adaptation_started_at", "")
        account.setdefault("adaptation_last_check_at", "")
        account.setdefault("adaptation_next_check_epoch", 0)
        account.setdefault("adaptation_checkpoints", 0)
        account.setdefault("adaptation_completed_at", "")
        if not isinstance(account.get("tags"), list):
            account["tags"] = []
        # Automatic lifecycle timing is centralized in global Settings.
        # Remove legacy per-account overrides during migration.
        account.pop("lifecycle_overrides", None)

    return cfg

def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with _JSON_WRITE_LOCK:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

_AUDIT_SECRET_FRAGMENTS = (
    "password", "passwd", "twofa", "api_key", "api_hash", "secret", "token",
    "credential", "authorization", "cookie",
)


def _audit_identifier(value, prefix):
    raw = str(value or "")
    if not raw:
        return ""
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}#{digest}"


def _redact_audit_text(value):
    text = str(value or "")
    text = re.sub(
        r"(?i)(https?://)[^/@:\s]+:[^/@\s]+@",
        r"\1***:***@",
        text,
    )
    text = re.sub(
        r"(?<!\d)(\+?\d{3})\d{3,8}(\d{4})(?!\d)",
        r"\1***\2",
        text,
    )
    text = re.sub(r"(?i)(account_)\d{7,15}", r"\1***", text)
    return text[:2000]


def redact_audit_details(details):
    """Return a recursively redacted audit payload safe for JSONL and SQLite."""
    def sanitize(key, value):
        lowered = str(key or "").casefold()
        if any(fragment in lowered for fragment in _AUDIT_SECRET_FRAGMENTS):
            return None, False
        if "session" in lowered:
            return _audit_identifier(value, "session"), True
        if lowered in {"ip", "observed_ip", "proxy_exit_ip"} or lowered.endswith("_ip"):
            return _audit_identifier(value, "ip"), True
        if "phone" in lowered:
            raw = str(value or "")
            return (f"***{raw[-4:]}" if raw else ""), True
        if isinstance(value, dict):
            result = {}
            for child_key, child_value in value.items():
                cleaned, keep = sanitize(child_key, child_value)
                if keep:
                    result[str(child_key)] = cleaned
            return result, True
        if isinstance(value, (list, tuple, set)):
            result = []
            for item in value:
                cleaned, keep = sanitize(key, item)
                if keep:
                    result.append(cleaned)
            return result, True
        if isinstance(value, str):
            return _redact_audit_text(value), True
        if value is None or isinstance(value, (bool, int, float)):
            return value, True
        return _redact_audit_text(value), True

    safe_details = {}
    for key, value in (details or {}).items():
        cleaned, keep = sanitize(key, value)
        if keep:
            safe_details[str(key)] = cleaned
    return safe_details


def append_audit_event(event_type, account=None, details=None):
    safe_details = redact_audit_details(details or {})

    record = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "event": str(event_type),
        "account_id": str((account or {}).get("id", "")),
        "phone_suffix": str((account or {}).get("phone", ""))[-4:],
        "session": _audit_identifier((account or {}).get("session", ""), "session"),
        "details": safe_details
    }
    with _AUDIT_WRITE_LOCK:
        with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as audit_file:
            audit_file.write(json.dumps(record, ensure_ascii=False) + "\n")

def process_spintax(text):
    pattern = re.compile(r'\{([^\{\}]+)\}')
    while True:
        match = pattern.search(text)
        if not match: break
        choices = match.group(1).split('|')
        text = text[:match.start()] + random.choice(choices) + text[match.end():]
    return text
