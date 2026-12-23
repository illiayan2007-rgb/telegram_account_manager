import json
import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import zipfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path

try:
    import pyzipper
except ImportError:
    pyzipper = None


SCHEMA_VERSION = 5

ACCOUNT_FOLDERS = {
    "active": "Активные",
    "temporary_restricted": "Временное ограничение",
    "permanent_restricted": "Постоянное ограничение",
    "archive": "Архив",
    "deleted": "Удалённые",
}

ACCOUNT_STATES = {
    "active": "Активен",
    "frozen": "Заморожен",
    "banned": "Заблокирован",
    "spam": "Ограничение сообщений",
    "other": "Другое",
}

JOB_OPEN_STATUSES = ("queued", "running", "retry")

HEALTH_LEVEL_LABELS = {
    "healthy": "Здоров",
    "attention": "Требует внимания",
    "restricted": "Ограничен",
    "critical": "Критично",
}


def _timestamp_epoch(value):
    text = str(value or "").strip()
    if not text:
        return 0.0
    for parser in (
        lambda item: datetime.fromisoformat(item),
        lambda item: datetime.strptime(item, "%Y-%m-%d %H:%M:%S"),
    ):
        try:
            return parser(text).timestamp()
        except (TypeError, ValueError):
            continue
    return 0.0


def calculate_account_health(account, *, now_epoch=None, stale_hours=36):
    """Return a conservative health score without guessing away restrictions."""
    now_epoch = float(now_epoch if now_epoch is not None else time.time())
    score = 100
    reasons = []
    status = str(account.get("status", "") or "")
    restriction = str(account.get("restriction_state", "none") or "none")
    spam_status = str(account.get("spam_bot_status", "not_checked") or "not_checked")
    operator_state = str(account.get("operator_state", "active") or "active")

    def deduct(points, reason):
        nonlocal score
        score -= max(0, int(points))
        if reason and reason not in reasons:
            reasons.append(reason)

    terminal = (
        operator_state == "banned"
        or restriction == "permanent"
        or status.startswith(("🔴 Аккаунт деактивирован", "🔴 Аккаунт удалён"))
    )
    authorization_required = (
        restriction == "authorization_required"
        or status.startswith(("🔴 Требуется вход", "🔴 Сессия"))
    )
    if terminal:
        score = 0
        reasons.append("аккаунт или Session недоступны окончательно")
    elif authorization_required:
        score = min(score, 15)
        reasons.append("требуется повторный вход")
    else:
        if spam_status == "permanent":
            deduct(70, "SpamBot сообщает постоянное ограничение")
        elif spam_status == "temporary":
            deduct(45, "SpamBot сообщает временное ограничение")
        elif spam_status == "limited":
            deduct(40, "ограничена отправка сообщений")
        elif spam_status in {"unknown", "error"}:
            deduct(8, "результат SpamBot требует проверки")
        elif spam_status == "not_checked":
            deduct(5, "SpamBot ещё не проверен")

        if restriction == "message_restricted_permanent":
            deduct(60, "активно постоянное ограничение сообщений")
        elif restriction in {"message_restricted", "peer_flood", "temporary"}:
            deduct(35, "активно ограничение сообщений")
        elif restriction == "flood_wait":
            deduct(25, "активен FloodWait")
        elif restriction == "technical":
            deduct(12, "есть техническая ошибка")
        if account.get("manual_review_required"):
            deduct(15, "нужна ручная проверка")
        if account.get("telegram_restricted"):
            deduct(25, "Telegram сообщает ограничение учётной записи")

        health_epoch = _timestamp_epoch(account.get("last_health_check_at"))
        if not health_epoch:
            deduct(25, "полная проверка ещё не выполнялась")
        elif now_epoch - health_epoch > max(1.0, float(stale_hours)) * 3600:
            deduct(12, "проверка здоровья устарела")

        proxy_required = bool(account.get("proxy_required"))
        if proxy_required and not account.get("proxy_id"):
            deduct(30, "обязательный прокси не назначен")
        if account.get("proxy_id"):
            route_status = str(account.get("proxy_route_status", "unverified") or "unverified")
            if route_status not in {"verified", "ok"}:
                deduct(12, "маршрут прокси не подтверждён")
            if account.get("proxy_geo_mismatch") or account.get("proxy_route_geo_mismatch"):
                deduct(35, "GEO прокси не совпадает")
            if account.get("proxy_route_duplicate"):
                deduct(35, "выходной IP используется повторно")

        twofa_status = str(account.get("twofa_status", "unknown") or "unknown")
        if twofa_status == "disabled":
            deduct(8, "2FA выключена")
        elif twofa_status == "unknown":
            deduct(4, "2FA не проверена")
        if account.get("client_profile_status") in {
            "review", "legacy_review", "needs_review", "unassigned"
        }:
            deduct(8, "профиль клиента требует проверки")
        if account.get("profile_has_avatar") is False:
            deduct(2, "нет аватара")
        if account.get("profile_has_username") is False:
            deduct(2, "нет username")

    score = max(0, min(100, int(score)))
    if score >= 85:
        level = "healthy"
    elif score >= 65:
        level = "attention"
    elif score >= 35:
        level = "restricted"
    else:
        level = "critical"
    return {
        "health_score": score,
        "health_level": level,
        "health_label": HEALTH_LEVEL_LABELS[level],
        "health_reasons": reasons[:8],
    }


def update_account_health(account, *, now_epoch=None, stale_hours=36):
    result = calculate_account_health(
        account, now_epoch=now_epoch, stale_hours=stale_hours
    )
    account.update(result)
    account["health_updated_at"] = datetime.now().isoformat(timespec="seconds")
    return result


def utc_now_text():
    return datetime.now().isoformat(timespec="seconds")


def normalize_account_metadata(account):
    account.setdefault("folder", "active")
    if account.get("folder") not in ACCOUNT_FOLDERS:
        account["folder"] = "active"
    account.setdefault("operator_state", "active")
    if account.get("operator_state") not in ACCOUNT_STATES:
        account["operator_state"] = "other"
    account.setdefault("restriction_state", "none")
    account.setdefault("last_error_category", "")
    account.setdefault("tags", [])
    if not isinstance(account.get("tags"), list):
        account["tags"] = []
    account["tags"] = sorted({str(item).strip() for item in account["tags"] if str(item).strip()})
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
    if not isinstance(account.get("client_profile"), dict):
        account["client_profile"] = {}
    account.setdefault("client_profile_status", "unassigned")
    account.setdefault("client_profile_error", "")
    account.setdefault("client_profile_signature", "")
    account.setdefault("client_profile_locked", False)
    account.setdefault("profile_gender", "")
    account.setdefault("profile_gender_source", "")
    account.setdefault("profile_has_avatar", None)
    account.setdefault("profile_has_username", bool(str(account.get("username", "") or "").strip()))
    account.setdefault("profile_avatar_files", [])
    if not isinstance(account.get("profile_avatar_files"), list):
        account["profile_avatar_files"] = []
    account.setdefault("spam_bot_status", "not_checked")
    account.setdefault("spam_bot_checked_at", "")
    account.setdefault("spam_bot_checked_epoch", 0)
    account.setdefault("spam_bot_summary", "")
    account.setdefault("spam_bot_clear_streak", 0)
    account.setdefault("telegram_restricted", False)
    account.setdefault("telegram_restriction_reasons", [])
    if not isinstance(account.get("telegram_restriction_reasons"), list):
        account["telegram_restriction_reasons"] = []
    account.setdefault("health_score", 0)
    account.setdefault("health_level", "critical")
    account.setdefault("health_label", HEALTH_LEVEL_LABELS["critical"])
    account.setdefault("health_reasons", [])
    if not isinstance(account.get("health_reasons"), list):
        account["health_reasons"] = []
    account.setdefault("health_updated_at", "")
    account.setdefault("adaptation_status", "not_started")
    account.setdefault("adaptation_started_at", "")
    account.setdefault("adaptation_last_check_at", "")
    account.setdefault("adaptation_next_check_epoch", 0)
    account.setdefault("adaptation_checkpoints", 0)
    account.setdefault("adaptation_completed_at", "")
    account.setdefault("session_guard_status", "new")
    account.setdefault("session_guard_baseline_captured", False)
    account.setdefault("session_guard_baseline_ids", [])
    if not isinstance(account.get("session_guard_baseline_ids"), list):
        account["session_guard_baseline_ids"] = []
    account.setdefault("session_guard_authorizations", [])
    if not isinstance(account.get("session_guard_authorizations"), list):
        account["session_guard_authorizations"] = []
    account.setdefault("session_guard_enrolled_epoch", 0)
    account.setdefault("session_guard_enrolled_at", "")
    account.setdefault("session_guard_last_check_epoch", 0)
    account.setdefault("session_guard_last_check_at", "")
    account.setdefault("session_guard_other_count", 0)
    account.setdefault("session_guard_new_count", 0)
    account.setdefault("session_guard_older_count", 0)
    account.setdefault("session_guard_risk_reason", "")
    account.setdefault("session_guard_last_error", "")
    account.setdefault("session_guard_pause_owned", False)
    return account


class ProfessionalStore:
    """SQLite-backed durable state for accounts, proxies, jobs and history.

    config.json remains a compatibility/settings file. Entity records in SQLite
    are authoritative after the first successful migration.
    """

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            str(self.db_path), timeout=30, check_same_thread=False
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        integrity = self._connection.execute("PRAGMA quick_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            self._connection.close()
            raise RuntimeError("Проверка целостности SQLite не пройдена. Восстановите резервную копию.")
        self._create_schema()
        self.recover_interrupted_jobs()

    def _create_schema(self):
        with self._lock, self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    phone TEXT NOT NULL DEFAULT '',
                    session_name TEXT NOT NULL DEFAULT '',
                    folder TEXT NOT NULL DEFAULT 'active',
                    operator_state TEXT NOT NULL DEFAULT 'active',
                    country TEXT NOT NULL DEFAULT '',
                    lifecycle_stage TEXT NOT NULL DEFAULT 'review',
                    status TEXT NOT NULL DEFAULT '',
                    proxy_id TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_accounts_phone ON accounts(phone);
                CREATE INDEX IF NOT EXISTS idx_accounts_session ON accounts(session_name);
                CREATE INDEX IF NOT EXISTS idx_accounts_folder ON accounts(folder);
                CREATE INDEX IF NOT EXISTS idx_accounts_state ON accounts(operator_state);
                CREATE INDEX IF NOT EXISTS idx_accounts_country ON accounts(country);
                CREATE INDEX IF NOT EXISTS idx_accounts_proxy ON accounts(proxy_id);

                CREATE TABLE IF NOT EXISTS proxies (
                    proxy_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    country TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    job_type TEXT NOT NULL,
                    account_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    run_after REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_status_due ON jobs(status, run_after);
                CREATE INDEX IF NOT EXISTS idx_jobs_account ON jobs(account_id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_open_dedupe
                    ON jobs(dedupe_key)
                    WHERE dedupe_key <> '' AND status IN ('queued', 'running', 'retry');

                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    account_id TEXT NOT NULL DEFAULT '',
                    phone_suffix TEXT NOT NULL DEFAULT '',
                    session_name TEXT NOT NULL DEFAULT '',
                    details_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_events_account_time
                    ON events(account_id, event_id DESC);
                CREATE INDEX IF NOT EXISTS idx_events_type_time
                    ON events(event_type, event_id DESC);

                CREATE TABLE IF NOT EXISTS config_snapshots (
                    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            self._set_meta("schema_version", str(SCHEMA_VERSION))

    def _set_meta(self, key, value):
        self._connection.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(key), str(value)),
        )

    def get_meta(self, key, default=""):
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM meta WHERE key=?", (str(key),)
            ).fetchone()
            return str(row["value"]) if row else default

    def bootstrap_config(self, config_data):
        """Import v14 JSON once, then hydrate entities from SQLite."""
        config_data = deepcopy(config_data)
        for account in config_data.get("accounts", []):
            normalize_account_metadata(account)
        with self._lock:
            count = self._connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            imported = self.get_meta("json_import_completed", "0") == "1"
        if not imported and count == 0:
            self.persist_config(config_data, create_snapshot=True)
            with self._lock, self._connection:
                self._set_meta("json_import_completed", "1")
                self._set_meta("json_imported_at", utc_now_text())
            return config_data

        accounts = self.load_accounts()
        proxies = self.load_proxies()
        if accounts or count:
            config_data["accounts"] = accounts
        if proxies or self.get_meta("json_import_completed", "0") == "1":
            config_data["proxies"] = proxies
        return config_data

    @staticmethod
    def _payload_text(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    ACCOUNT_UPSERT_SQL = """
        INSERT INTO accounts(
            account_id, phone, session_name, folder, operator_state,
            country, lifecycle_stage, status, proxy_id, payload_json,
            created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(account_id) DO UPDATE SET
            phone=excluded.phone,
            session_name=excluded.session_name,
            folder=excluded.folder,
            operator_state=excluded.operator_state,
            country=excluded.country,
            lifecycle_stage=excluded.lifecycle_stage,
            status=excluded.status,
            proxy_id=excluded.proxy_id,
            payload_json=excluded.payload_json,
            updated_at=excluded.updated_at
    """

    def _account_row(self, account, now):
        return (
            str(account["id"]),
            str(account.get("phone", "")),
            str(account.get("session", "")),
            str(account.get("folder", "active")),
            str(account.get("operator_state", "active")),
            str(account.get("country", "")),
            str(account.get("lifecycle_stage", "review")),
            str(account.get("status", "")),
            str(account.get("proxy_id", "")),
            self._payload_text(account),
            str(account.get("created_at") or account.get("added_at") or now),
            now,
        )

    def upsert_account(self, account):
        """Write one account row without rewriting the whole table.

        Daily automation touches one account at a time; a full persist per touch
        is O(all accounts) of I/O for a single field change.
        """
        account = normalize_account_metadata(account)
        if not str(account.get("id", "")).strip():
            account["id"] = str(uuid.uuid4())
        now = utc_now_text()
        with self._lock, self._connection:
            self._connection.execute(
                self.ACCOUNT_UPSERT_SQL, self._account_row(account, now)
            )
            self._set_meta("last_persist_at", now)
        return account

    def persist_config(self, config_data, create_snapshot=False):
        accounts = []
        for raw in config_data.get("accounts", []):
            if not isinstance(raw, dict):
                continue
            account = normalize_account_metadata(raw)
            if not str(account.get("id", "")).strip():
                account["id"] = str(uuid.uuid4())
            accounts.append(account)
        proxies = [item for item in config_data.get("proxies", []) if isinstance(item, dict)]

        now = utc_now_text()
        account_ids = {str(account["id"]) for account in accounts}
        proxy_ids = {str(proxy.get("id", "")) for proxy in proxies if str(proxy.get("id", ""))}
        with self._lock, self._connection:
            for account in accounts:
                self._connection.execute(
                    self.ACCOUNT_UPSERT_SQL, self._account_row(account, now)
                )
            if account_ids:
                marks = ",".join("?" for _ in account_ids)
                self._connection.execute(
                    f"DELETE FROM accounts WHERE account_id NOT IN ({marks})",
                    tuple(sorted(account_ids)),
                )
            else:
                self._connection.execute("DELETE FROM accounts")

            for proxy in proxies:
                proxy_id = str(proxy.get("id", "")).strip()
                if not proxy_id:
                    continue
                self._connection.execute(
                    """
                    INSERT INTO proxies(
                        proxy_id, name, country, status, enabled, payload_json,
                        created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(proxy_id) DO UPDATE SET
                        name=excluded.name,
                        country=excluded.country,
                        status=excluded.status,
                        enabled=excluded.enabled,
                        payload_json=excluded.payload_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        proxy_id,
                        str(proxy.get("name", "")),
                        str(proxy.get("country", "")),
                        str(proxy.get("status", "")),
                        1 if proxy.get("enabled", True) else 0,
                        self._payload_text(proxy),
                        str(proxy.get("created_at") or now),
                        now,
                    ),
                )
            if proxy_ids:
                marks = ",".join("?" for _ in proxy_ids)
                self._connection.execute(
                    f"DELETE FROM proxies WHERE proxy_id NOT IN ({marks})",
                    tuple(sorted(proxy_ids)),
                )
            else:
                self._connection.execute("DELETE FROM proxies")

            self._set_meta("last_persist_at", now)
            if create_snapshot:
                self._connection.execute(
                    "INSERT INTO config_snapshots(created_at, payload_json) VALUES(?, ?)",
                    (now, self._payload_text(config_data)),
                )
                self._connection.execute(
                    "DELETE FROM config_snapshots WHERE snapshot_id NOT IN "
                    "(SELECT snapshot_id FROM config_snapshots ORDER BY snapshot_id DESC LIMIT 10)"
                )

    def load_accounts(self):
        with self._lock:
            rows = self._connection.execute(
                "SELECT payload_json FROM accounts ORDER BY created_at, account_id"
            ).fetchall()
        result = []
        for row in rows:
            try:
                result.append(normalize_account_metadata(json.loads(row["payload_json"])))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        return result

    def load_proxies(self):
        with self._lock:
            rows = self._connection.execute(
                "SELECT payload_json FROM proxies ORDER BY created_at, proxy_id"
            ).fetchall()
        result = []
        for row in rows:
            try:
                item = json.loads(row["payload_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(item, dict):
                result.append(item)
        return result

    def append_event(self, event_type, account=None, details=None):
        account = account or {}
        session_name = str(account.get("session", ""))
        session_identifier = (
            f"session#{hashlib.sha256(session_name.encode('utf-8')).hexdigest()[:12]}"
            if session_name else ""
        )
        record = (
            utc_now_text(),
            str(event_type),
            str(account.get("id", "")),
            str(account.get("phone", ""))[-4:],
            session_identifier,
            self._payload_text(details or {}),
        )
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO events(
                    timestamp, event_type, account_id, phone_suffix,
                    session_name, details_json
                ) VALUES(?,?,?,?,?,?)
                """,
                record,
            )
            self._connection.execute(
                "DELETE FROM events WHERE event_id NOT IN "
                "(SELECT event_id FROM events ORDER BY event_id DESC LIMIT 100000)"
            )

    def events_for_account(self, account_id, limit=200):
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT timestamp, event_type, phone_suffix, session_name, details_json
                FROM events WHERE account_id=? ORDER BY event_id DESC LIMIT ?
                """,
                (str(account_id), max(1, min(2000, int(limit)))),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["details"] = json.loads(item.pop("details_json"))
            except Exception:
                item["details"] = {}
                item.pop("details_json", None)
            result.append(item)
        return result

    def event_counts_since(self, hours=24):
        cutoff = datetime.fromtimestamp(
            time.time() - max(0.0, float(hours)) * 3600
        ).isoformat(timespec="seconds")
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT event_type, COUNT(*) AS total
                FROM events WHERE timestamp>=?
                GROUP BY event_type ORDER BY total DESC, event_type
                """,
                (cutoff,),
            ).fetchall()
        return {str(row["event_type"]): int(row["total"]) for row in rows}

    def ensure_job(
        self, job_type, account_id="", payload=None, *, dedupe_key="",
        max_attempts=3, run_after=0
    ):
        now = utc_now_text()
        dedupe_key = str(dedupe_key or "")
        with self._lock, self._connection:
            if dedupe_key:
                row = self._connection.execute(
                    """
                    SELECT job_id FROM jobs
                    WHERE dedupe_key=? AND status IN ('queued','running','retry')
                    ORDER BY created_at LIMIT 1
                    """,
                    (dedupe_key,),
                ).fetchone()
                if row:
                    return str(row["job_id"])
                reusable = self._connection.execute(
                    "SELECT job_id FROM jobs WHERE dedupe_key=? ORDER BY updated_at DESC LIMIT 1",
                    (dedupe_key,),
                ).fetchone()
                if reusable:
                    job_id = str(reusable["job_id"])
                    self._connection.execute(
                        """
                        UPDATE jobs SET job_type=?, account_id=?, status='queued',
                            payload_json=?, run_after=?, attempts=0, max_attempts=?,
                            last_error='', updated_at=?, started_at='', finished_at=''
                        WHERE job_id=?
                        """,
                        (
                            str(job_type), str(account_id or ""), self._payload_text(payload or {}),
                            float(run_after or 0), max(1, int(max_attempts)), now, job_id,
                        ),
                    )
                    return job_id
            job_id = str(uuid.uuid4())
            self._connection.execute(
                """
                INSERT INTO jobs(
                    job_id, dedupe_key, job_type, account_id, status,
                    payload_json, run_after, attempts, max_attempts,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id, dedupe_key, str(job_type), str(account_id or ""),
                    "queued", self._payload_text(payload or {}), float(run_after or 0),
                    0, max(1, int(max_attempts)), now, now,
                ),
            )
            return job_id

    def start_job(self, job_id):
        now = utc_now_text()
        with self._lock, self._connection:
            self._connection.execute(
                """
                UPDATE jobs SET status='running', attempts=attempts+1,
                    started_at=?, updated_at=?, last_error=''
                WHERE job_id=?
                """,
                (now, now, str(job_id)),
            )

    def complete_job(self, job_id):
        now = utc_now_text()
        with self._lock, self._connection:
            self._connection.execute(
                """
                UPDATE jobs SET status='done', finished_at=?, updated_at=?
                WHERE job_id=?
                """,
                (now, now, str(job_id)),
            )

    def fail_job(self, job_id, error, retry_delay=60):
        now = utc_now_text()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT attempts, max_attempts FROM jobs WHERE job_id=?",
                (str(job_id),),
            ).fetchone()
            if not row:
                return "missing"
            # A generic operation journal cannot safely recreate an arbitrary
            # Telegram coroutine after restart. Record an honest terminal failure;
            # a later user/autorun attempt will reuse the dedupe row explicitly.
            status = "failed"
            self._connection.execute(
                """
                UPDATE jobs SET status=?, run_after=?, last_error=?,
                    updated_at=?, finished_at=? WHERE job_id=?
                """,
                (
                    status,
                    0,
                    str(error)[:1000],
                    now,
                    now,
                    str(job_id),
                ),
            )
            return status

    def recover_interrupted_jobs(self):
        now = utc_now_text()
        with self._lock, self._connection:
            self._connection.execute(
                """
                UPDATE jobs SET status='failed', run_after=0,
                    last_error=CASE
                        WHEN last_error='' THEN 'Программа была остановлена во время задания'
                        ELSE last_error
                    END,
                    updated_at=?, finished_at=?
                WHERE status IN ('queued','running','retry')
                """,
                (now, now),
            )

    def due_jobs(self, limit=100):
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('queued','retry') AND run_after<=?
                ORDER BY created_at LIMIT ?
                """,
                (time.time(), max(1, min(1000, int(limit)))),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.pop("payload_json"))
            except Exception:
                item["payload"] = {}
                item.pop("payload_json", None)
            result.append(item)
        return result

    def job_counts(self):
        with self._lock:
            rows = self._connection.execute(
                "SELECT status, COUNT(*) AS total FROM jobs GROUP BY status"
            ).fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}

    def runtime_maintenance(self, event_retention_days=90, job_retention_days=30):
        """Bound long-lived history without VACUUM pauses; safe for 24/7 use."""
        event_days = max(0, int(event_retention_days or 0))
        job_days = max(0, int(job_retention_days or 0))
        deleted_events = 0
        deleted_jobs = 0
        now = time.time()
        with self._lock, self._connection:
            if event_days > 0:
                cutoff = datetime.fromtimestamp(now - event_days * 86400).isoformat(timespec="seconds")
                cursor = self._connection.execute("DELETE FROM events WHERE timestamp < ?", (cutoff,))
                deleted_events = max(0, int(cursor.rowcount or 0))
            if job_days > 0:
                cutoff = datetime.fromtimestamp(now - job_days * 86400).isoformat(timespec="seconds")
                cursor = self._connection.execute(
                    "DELETE FROM jobs WHERE status IN ('done','failed') AND updated_at < ?",
                    (cutoff,),
                )
                deleted_jobs = max(0, int(cursor.rowcount or 0))
            # PRAGMA optimize is intentionally lightweight; VACUUM is not run automatically.
            self._connection.execute("PRAGMA optimize")
        return {"events": deleted_events, "jobs": deleted_jobs}

    def checkpoint(self):
        with self._lock:
            self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def backup_database(self, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(destination))
            try:
                self._connection.backup(target)
            finally:
                target.close()

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.commit()
                self._connection.close()
                self._connection = None


class BackupManager:
    def __init__(self, backup_dir, store):
        self.backup_dir = Path(backup_dir)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.store = store

    @staticmethod
    def backup_requires_password(path):
        with zipfile.ZipFile(path, "r") as archive:
            return any(info.flag_bits & 0x1 for info in archive.infolist())

    @classmethod
    def _open_backup(cls, path, mode="r", password=None):
        password_bytes = (
            password.encode("utf-8") if isinstance(password, str) else password
        )
        encrypted = mode.startswith("w") and bool(password_bytes)
        if not encrypted and mode.startswith("r"):
            encrypted = cls.backup_requires_password(path)
        if encrypted:
            if pyzipper is None:
                raise RuntimeError(
                    "Для зашифрованной резервной копии установите зависимости из requirements.txt"
                )
            archive_options = {"compression": pyzipper.ZIP_DEFLATED}
            if mode.startswith("w"):
                archive_options["encryption"] = pyzipper.WZ_AES
            archive = pyzipper.AESZipFile(path, mode, **archive_options)
            if password_bytes:
                archive.setpassword(password_bytes)
            if mode.startswith("w"):
                archive.setencryption(pyzipper.WZ_AES, nbits=256)
            return archive
        return zipfile.ZipFile(path, mode, compression=zipfile.ZIP_DEFLATED)

    def create_backup(
        self, config_file, sessions_dir, *, reason="manual", retention=10,
        password=None,
    ):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_reason = "".join(ch for ch in str(reason) if ch.isalnum() or ch in "_-")[:30] or "backup"
        final_path = self.backup_dir / f"manager_{stamp}_{safe_reason}_{uuid.uuid4().hex[:6]}.zip"
        temp_archive = self.backup_dir / f".{uuid.uuid4().hex}.zip.tmp"
        temp_db = self.backup_dir / f".{stamp}_{uuid.uuid4().hex}.db"
        self.store.backup_database(temp_db)
        try:
            with self._open_backup(temp_archive, "w", password=password) as archive:
                archive.write(temp_db, "manager.db")
                config_file = Path(config_file)
                if config_file.exists():
                    archive.write(config_file, "config.json")
                sessions_dir = Path(sessions_dir)
                if sessions_dir.exists():
                    with tempfile.TemporaryDirectory(prefix="tam_sessions_backup_") as temp_sessions:
                        for path in sessions_dir.rglob("*"):
                            if not path.is_file() or path.name.endswith(("-wal", "-shm", "-journal", ".tmp")):
                                continue
                            archive_name = str(Path("sessions") / path.relative_to(sessions_dir))
                            if path.suffix.lower() != ".session":
                                archive.write(path, archive_name)
                                continue
                            snapshot = Path(temp_sessions) / f"{uuid.uuid4().hex}.session"
                            source = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
                            target = sqlite3.connect(str(snapshot))
                            try:
                                source.backup(target)
                            finally:
                                target.close()
                                source.close()
                            archive.write(snapshot, archive_name)
                archive.writestr(
                    "backup_manifest.json",
                    json.dumps(
                        {
                            "created_at": utc_now_text(),
                            "reason": reason,
                            "schema_version": SCHEMA_VERSION,
                            "encrypted": bool(password),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
            self.validate_backup(temp_archive, password=password)
            os.replace(temp_archive, final_path)
        finally:
            try:
                temp_db.unlink()
            except OSError:
                pass
            try:
                temp_archive.unlink()
            except OSError:
                pass
        self.apply_retention(retention)
        return final_path

    @staticmethod
    def _managed_backup(path):
        path = Path(path)
        if not path.is_file() or not re.fullmatch(
            r"manager_\d{8}_\d{6}_[A-Za-z0-9_-]+(?:_[0-9a-fA-F]{6})?\.zip",
            path.name,
        ):
            return False
        try:
            with zipfile.ZipFile(path, "r") as archive:
                names = set(archive.namelist())
            return "manager.db" in names and "backup_manifest.json" in names
        except (OSError, zipfile.BadZipFile):
            return False

    def apply_retention(self, retention, max_age_days=0, now=None):
        """Delete only recognized backups, keeping at least the newest one."""
        try:
            keep = max(1, int(retention))
        except (TypeError, ValueError):
            keep = 10
        try:
            age_days = max(0, int(max_age_days or 0))
        except (TypeError, ValueError):
            age_days = 0
        recognized = []
        skipped = 0
        for path in self.backup_dir.glob("manager_*.zip"):
            if not self._managed_backup(path):
                skipped += 1
                continue
            try:
                recognized.append((path, path.stat().st_mtime, path.stat().st_size))
            except OSError:
                skipped += 1
        recognized.sort(key=lambda item: item[1], reverse=True)

        delete_paths = {item[0] for item in recognized[keep:]}
        if age_days and len(recognized) > 1:
            cutoff = float(time.time() if now is None else now) - age_days * 86400
            delete_paths.update(
                path for path, modified, _size in recognized[1:] if modified <= cutoff
            )

        deleted = 0
        deleted_bytes = 0
        failed = 0
        sizes = {path: size for path, _modified, size in recognized}
        for path in sorted(delete_paths, key=lambda item: item.name):
            try:
                path.unlink()
                deleted += 1
                deleted_bytes += int(sizes.get(path, 0) or 0)
            except OSError:
                failed += 1
        return {
            "deleted": deleted,
            "bytes": deleted_bytes,
            "failed": failed,
            "skipped_unrecognized": skipped,
            "kept": len(recognized) - deleted,
        }

    def _apply_retention(self, retention):
        """Compatibility wrapper for older integrations."""
        return self.apply_retention(retention)

    @classmethod
    def validate_backup(cls, path, password=None):
        path = Path(path)
        if cls.backup_requires_password(path) and not password:
            raise ValueError("Резервная копия защищена паролем")
        try:
            archive_context = cls._open_backup(path, "r", password=password)
        except (RuntimeError, ValueError) as exc:
            raise ValueError(str(exc)) from exc
        try:
            with archive_context as archive:
                names = set(archive.namelist())
                if "manager.db" not in names or "backup_manifest.json" not in names:
                    raise ValueError("Это не резервная копия Telegram Account Manager v15")
                bad = archive.testzip()
                if bad:
                    raise ValueError(f"Повреждён файл внутри архива: {bad}")
                for name in names:
                    normalized = Path(name)
                    if normalized.is_absolute() or ".." in normalized.parts:
                        raise ValueError("Архив содержит небезопасный путь")
                with tempfile.TemporaryDirectory(prefix="tam_backup_check_") as temp_dir:
                    db_path = Path(temp_dir) / "manager.db"
                    db_path.write_bytes(archive.read("manager.db"))
                    connection = sqlite3.connect(str(db_path))
                    try:
                        result = connection.execute("PRAGMA quick_check").fetchone()
                    finally:
                        connection.close()
                    if not result or str(result[0]).lower() != "ok":
                        raise ValueError("SQLite внутри резервной копии повреждена")
                    if "config.json" in names:
                        try:
                            config = json.loads(archive.read("config.json").decode("utf-8"))
                        except Exception as exc:
                            raise ValueError("config.json внутри резервной копии повреждён") from exc
                        if not isinstance(config, dict):
                            raise ValueError("config.json внутри резервной копии имеет неверный формат")
                    for session_name in sorted(
                        name for name in names if name.startswith("sessions/") and name.endswith(".session")
                    ):
                        session_path = Path(temp_dir) / f"session_{uuid.uuid4().hex}.db"
                        session_path.write_bytes(archive.read(session_name))
                        session_connection = sqlite3.connect(str(session_path))
                        try:
                            session_result = session_connection.execute("PRAGMA quick_check").fetchone()
                        finally:
                            session_connection.close()
                        if not session_result or str(session_result[0]).lower() != "ok":
                            raise ValueError(f"Session внутри копии повреждена: {session_name}")
        except (RuntimeError, NotImplementedError) as exc:
            raise ValueError("Неверный пароль или неподдерживаемое шифрование backup") from exc
        return True

    @classmethod
    def stage_restore(cls, backup_path, restore_dir, password=None):
        """Validate and stage files. They are applied by the next app start."""
        cls.validate_backup(backup_path, password=password)
        restore_dir = Path(restore_dir)
        if restore_dir.exists():
            shutil.rmtree(restore_dir)
        restore_dir.mkdir(parents=True, exist_ok=True)
        with cls._open_backup(backup_path, "r", password=password) as archive:
            archive.extractall(restore_dir)
        (restore_dir / "RESTORE_READY").write_text(utc_now_text(), encoding="utf-8")
        return restore_dir


def _write_restore_journal(path, payload):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp_path, path)


def _rollback_interrupted_restore(base_dir, journal_path):
    if not journal_path.exists():
        return False
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        rollback_dir = base_dir / str(journal.get("rollback_dir", ""))
        restore_dir = base_dir / str(journal.get("restore_dir", ""))
        if journal.get("phase") == "committed":
            shutil.rmtree(rollback_dir, ignore_errors=True)
            journal_path.unlink(missing_ok=True)
            return False
        if not rollback_dir.is_dir():
            raise RuntimeError("Не найдена папка отката незавершённого восстановления")
        original_exists = journal.get("original_exists", {})
        for name in ("manager.db", "config.json", "sessions"):
            current = base_dir / name
            old = rollback_dir / name
            had_original = bool(original_exists.get(name, old.exists()))
            # If the original was never moved, this transaction had not reached
            # the swap for this item yet; the current path is still authoritative.
            if had_original and not old.exists():
                continue
            if current.exists():
                displaced = restore_dir / name
                displaced.parent.mkdir(parents=True, exist_ok=True)
                if displaced.exists():
                    if displaced.is_dir():
                        shutil.rmtree(displaced)
                    else:
                        displaced.unlink()
                os.replace(current, displaced)
            if had_original and old.exists():
                os.replace(old, current)
        shutil.rmtree(rollback_dir, ignore_errors=True)
        journal_path.unlink(missing_ok=True)
        return True
    except Exception as exc:
        raise RuntimeError(f"Не удалось откатить прерванное восстановление: {exc}") from exc


def apply_staged_restore(base_dir, restore_dir):
    """Apply a staged restore as an exact directory swap with crash rollback."""
    base_dir = Path(base_dir)
    restore_dir = Path(restore_dir)
    journal_path = base_dir / ".restore_transaction.json"
    _rollback_interrupted_restore(base_dir, journal_path)
    marker = restore_dir / "RESTORE_READY"
    if not marker.exists():
        return False
    rollback_dir = base_dir / f".restore_rollback_{uuid.uuid4().hex}"
    rollback_dir.mkdir(parents=True, exist_ok=False)
    journal = {
        "rollback_dir": rollback_dir.name,
        "restore_dir": restore_dir.name,
        "started_at": utc_now_text(),
        "phase": "swapping",
        "original_exists": {
            name: (base_dir / name).exists()
            for name in ("manager.db", "config.json", "sessions")
        },
    }
    _write_restore_journal(journal_path, journal)
    for suffix in ("-wal", "-shm"):
        stale = base_dir / f"manager.db{suffix}"
        try:
            stale.unlink()
        except FileNotFoundError:
            pass
    try:
        for name in ("manager.db", "config.json", "sessions"):
            current = base_dir / name
            if current.exists():
                os.replace(current, rollback_dir / name)

        for name in ("manager.db", "config.json"):
            source = restore_dir / name
            if source.exists():
                os.replace(source, base_dir / name)
        source_sessions = restore_dir / "sessions"
        if source_sessions.exists():
            os.replace(source_sessions, base_dir / "sessions")
        else:
            (base_dir / "sessions").mkdir(parents=True, exist_ok=True)

        journal["phase"] = "committed"
        journal["committed_at"] = utc_now_text()
        _write_restore_journal(journal_path, journal)
        shutil.rmtree(rollback_dir)
        journal_path.unlink(missing_ok=True)
        shutil.rmtree(restore_dir, ignore_errors=True)
        return True
    except Exception:
        _rollback_interrupted_restore(base_dir, journal_path)
        raise
