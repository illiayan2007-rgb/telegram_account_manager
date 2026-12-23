from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable

APP_ID = "telegram-account-manager"
MANIFEST_NAME = "update_manifest.json"
VERSION_FILE = "app_version.json"
UPDATE_DIR_NAME = "UPDATE"
PENDING_STATE_NAME = ".pending_update.json"
ROLLBACK_LAST_NAME = "update_rollback_last.zip"
ROLLBACK_PENDING_PREFIX = ".update_rollback_pending_"
ROLLBACK_LAST_PENDING_NAME = ".rollback_last_pending"
UPDATE_HISTORY_NAME = "update_history.jsonl"

# Update packages are code/data updates, never replacements for live user state.
PROTECTED_EXACT = {
    "manager.db",
    "config.json",
    "custom_geos.json",
    "contact-queue.json",
    "autopilot-schedule.json",
    "group-join-queue.json",
    "ai-managed-dialogs.json",
    "account-ledger.json",
    "notifications.json",
    "runtime-metrics.jsonl",
    ".state_restore_pending.zip",
    UPDATE_HISTORY_NAME,
}
PROTECTED_PREFIXES = (
    "sessions/",
    "backups/",
    "logs/",
    ".venv/",
    f"{UPDATE_DIR_NAME}/",
    "avatars/",
    "profile_packs/",
)


class UpdateError(RuntimeError):
    pass


@dataclass
class UpdateSession:
    package_path: Path
    version: str
    backup_path: Path
    affected_paths: list[str]
    previous_version: str = ""


def _status(callback: Callable[[str], None] | None, text: str) -> None:
    if callback:
        callback(text)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _version_tuple(value: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(value))
    if not parts:
        raise UpdateError(f"Некорректная версия: {value!r}")
    return tuple(int(x) for x in parts)


def _safe_relpath(value: str) -> str:
    normalized = str(value).replace("\\", "/").strip()
    pure = PurePosixPath(normalized)
    if not normalized or normalized.startswith("/") or pure.is_absolute():
        raise UpdateError(f"Недопустимый путь в обновлении: {value!r}")
    if any(part in ("", ".", "..") for part in pure.parts):
        raise UpdateError(f"Недопустимый путь в обновлении: {value!r}")
    return pure.as_posix()


def _is_protected(relpath: str) -> bool:
    rel = relpath.replace("\\", "/")
    if rel in PROTECTED_EXACT:
        return True
    return any(rel.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def _assert_allowed_path(relpath: str) -> None:
    if relpath == VERSION_FILE:
        raise UpdateError(f"{VERSION_FILE} управляется updater-ом и не должен лежать внутри пакета")
    if _is_protected(relpath):
        raise UpdateError(f"Пакет пытается заменить пользовательские данные: {relpath}")


def current_version(base_dir: str | Path) -> str:
    base = Path(base_dir)
    version_path = base / VERSION_FILE
    if version_path.exists():
        try:
            payload = json.loads(version_path.read_text(encoding="utf-8"))
            version = str(payload.get("version", "")).strip()
            if version:
                _version_tuple(version)
                return version
        except Exception:
            pass

    # Compatibility with builds created before app_version.json existed.
    main_path = base / "main.py"
    if main_path.exists():
        text = main_path.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r"Telegram Account Manager v([0-9]+(?:\.[0-9]+)+)", text)
        if match:
            return match.group(1)
    return "0"


def write_current_version(base_dir: str | Path, version: str) -> None:
    _version_tuple(version)
    _atomic_write_json(
        Path(base_dir) / VERSION_FILE,
        {"app_id": APP_ID, "version": version, "updated_at": int(time.time())},
    )


def ensure_update_dir(base_dir: str | Path) -> Path:
    update_dir = Path(base_dir) / UPDATE_DIR_NAME
    update_dir.mkdir(parents=True, exist_ok=True)
    guide = update_dir / "PUT_UPDATE_ZIP_HERE.txt"
    if not guide.exists():
        guide.write_text(
            "Поместите сюда ZIP-пакет обновления Telegram Account Manager.\n"
            "При следующем обычном запуске программа проверит и применит его автоматически.\n"
            "После успешного обновления ZIP будет удалён. При ошибке пакет останется здесь.\n",
            encoding="utf-8",
        )
    return update_dir


def _load_manifest(package_path: Path) -> tuple[dict, zipfile.ZipFile]:
    try:
        archive = zipfile.ZipFile(package_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise UpdateError(f"Повреждён ZIP обновления {package_path.name}: {exc}") from exc
    try:
        if MANIFEST_NAME not in archive.namelist():
            raise UpdateError(f"В {package_path.name} нет {MANIFEST_NAME}")
        manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
    except Exception:
        archive.close()
        raise
    return manifest, archive


def _validate_manifest(base_dir: Path, package_path: Path, manifest: dict, archive: zipfile.ZipFile) -> tuple[str, list[dict], list[str]]:
    if int(manifest.get("schema_version", 0) or 0) != 1:
        raise UpdateError("Неподдерживаемая схема пакета обновления")
    if str(manifest.get("app_id", "")) != APP_ID:
        raise UpdateError("Этот ZIP предназначен для другого приложения")

    target_version = str(manifest.get("version", "")).strip()
    target_tuple = _version_tuple(target_version)
    installed = current_version(base_dir)
    installed_tuple = _version_tuple(installed)
    if target_tuple <= installed_tuple:
        return target_version, [], []

    minimum = str(manifest.get("minimum_version", "")).strip()
    if minimum and installed_tuple < _version_tuple(minimum):
        raise UpdateError(
            f"Обновление {target_version} требует минимум {minimum}, установлено {installed}"
        )
    maximum = str(manifest.get("maximum_version", "")).strip()
    if maximum and installed_tuple > _version_tuple(maximum):
        raise UpdateError(
            f"Обновление {target_version} рассчитано максимум на {maximum}, установлено {installed}"
        )

    raw_files = manifest.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise UpdateError("В manifest нет списка обновляемых файлов")

    files: list[dict] = []
    declared = set()
    for item in raw_files:
        if not isinstance(item, dict):
            raise UpdateError("Некорректная запись files в manifest")
        rel = _safe_relpath(item.get("path", ""))
        _assert_allowed_path(rel)
        expected = str(item.get("sha256", "")).lower().strip()
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise UpdateError(f"Некорректный SHA-256 для {rel}")
        if rel in declared:
            raise UpdateError(f"Дубликат файла в manifest: {rel}")
        if rel not in archive.namelist():
            raise UpdateError(f"В ZIP отсутствует заявленный файл: {rel}")
        declared.add(rel)
        files.append({"path": rel, "sha256": expected})

    delete: list[str] = []
    for value in manifest.get("delete", []) or []:
        rel = _safe_relpath(value)
        _assert_allowed_path(rel)
        if rel in declared:
            raise UpdateError(f"Файл одновременно обновляется и удаляется: {rel}")
        delete.append(rel)

    # Reject undeclared payload files. Directories are fine.
    for info in archive.infolist():
        name = info.filename.replace("\\", "/")
        if info.is_dir() or name == MANIFEST_NAME:
            continue
        rel = _safe_relpath(name)
        if rel not in declared:
            raise UpdateError(f"В ZIP есть незаявленный файл: {rel}")
        # Refuse Unix symlink entries.
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise UpdateError(f"Символические ссылки в обновлении запрещены: {rel}")

    return target_version, files, delete


def _create_backup(base_dir: Path, backup_path: Path, affected: Iterable[str]) -> None:
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[str] = []
    absent: list[str] = []
    with zipfile.ZipFile(backup_path, "w", compression=zipfile.ZIP_DEFLATED) as backup:
        for rel in sorted(set(affected)):
            path = base_dir / Path(*PurePosixPath(rel).parts)
            if path.exists():
                if not path.is_file():
                    raise UpdateError(f"Updater поддерживает замену/удаление файлов, не каталогов: {rel}")
                backup.write(path, arcname=f"files/{rel}")
                existing.append(rel)
            else:
                absent.append(rel)
        backup.writestr(
            "rollback_manifest.json",
            json.dumps({"existing": existing, "absent": absent}, ensure_ascii=False, indent=2),
        )


def _restore_backup(base_dir: Path, backup_path: Path) -> None:
    if not backup_path.exists():
        raise UpdateError(f"Не найден rollback-backup: {backup_path}")
    with zipfile.ZipFile(backup_path, "r") as backup:
        manifest = json.loads(backup.read("rollback_manifest.json").decode("utf-8"))
        existing = [_safe_relpath(x) for x in manifest.get("existing", [])]
        absent = [_safe_relpath(x) for x in manifest.get("absent", [])]
        for rel in absent:
            dest = base_dir / Path(*PurePosixPath(rel).parts)
            if dest.exists() and dest.is_file():
                dest.unlink()
        for rel in existing:
            dest = base_dir / Path(*PurePosixPath(rel).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = backup.read(f"files/{rel}")
            tmp = dest.with_name(dest.name + ".tam-rollback.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)


def _pending_state_path(base_dir: Path) -> Path:
    return ensure_update_dir(base_dir) / PENDING_STATE_NAME


def recover_incomplete_update(base_dir: str | Path, status_callback: Callable[[str], None] | None = None) -> bool:
    base = Path(base_dir)
    state_path = _pending_state_path(base)
    if not state_path.exists():
        return False
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        backup_path = Path(state["backup_path"])
        if not backup_path.is_absolute():
            backup_path = base / backup_path
        _status(status_callback, "Восстанавливаю предыдущую версию после прерванного обновления…")
        _restore_backup(base, backup_path)
        state_path.unlink(missing_ok=True)
        backup_path.unlink(missing_ok=True)
        package_value = state.get("package_path")
        if package_value:
            mark_update_failed(Path(package_value), "Обновление было прервано и автоматически откачено")
        return True
    except Exception as exc:
        raise UpdateError(f"Не удалось восстановить прерванное обновление: {exc}") from exc


def list_update_packages(base_dir: str | Path) -> list[Path]:
    update_dir = ensure_update_dir(base_dir)
    candidates = [
        p for p in update_dir.iterdir()
        if p.is_file() and p.suffix.lower() == ".zip" and not package_is_marked_failed(p)
    ]
    decorated: list[tuple[tuple[int, ...], float, Path]] = []
    for package in candidates:
        try:
            manifest, archive = _load_manifest(package)
            try:
                version = _version_tuple(str(manifest.get("version", "")))
            finally:
                archive.close()
            decorated.append((version, package.stat().st_mtime, package))
        except Exception:
            # Keep invalid packages visible; they will raise a clear error when selected.
            decorated.append(((10**9,), package.stat().st_mtime, package))
    decorated.sort(key=lambda row: (row[0], row[1], row[2].name.lower()))
    return [row[2] for row in decorated]


def apply_update_package(
    base_dir: str | Path,
    package_path: str | Path,
    status_callback: Callable[[str], None] | None = None,
) -> UpdateSession | None:
    base = Path(base_dir)
    package = Path(package_path)
    installed = current_version(base)
    manifest, archive = _load_manifest(package)
    try:
        target_version, files, delete = _validate_manifest(base, package, manifest, archive)
        if not files:
            # Already installed / stale package: clean it automatically.
            clear_failed_marker(package)
            package.unlink(missing_ok=True)
            return None

        _status(status_callback, f"Проверяю пакет обновления {target_version}…")
        staged: dict[str, bytes] = {}
        for item in files:
            rel = item["path"]
            data = archive.read(rel)
            if _sha256_bytes(data) != item["sha256"]:
                raise UpdateError(f"Контрольная сумма не совпадает: {rel}")
            if rel.lower().endswith(".py"):
                try:
                    compile(data.decode("utf-8-sig"), rel, "exec")
                except Exception as exc:
                    raise UpdateError(f"Python-файл {rel} не проходит синтаксическую проверку: {exc}") from exc
            staged[rel] = data
    finally:
        archive.close()

    # Include the updater-managed version marker in rollback so a crash during
    # final commit can restore both code and the installed version number.
    affected = sorted(set(staged) | set(delete) | {VERSION_FILE})
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup_path = base / "backups" / f"{ROLLBACK_PENDING_PREFIX}{stamp}.zip"
    _status(status_callback, "Создаю точку отката программных файлов…")
    _create_backup(base, backup_path, affected)

    state_path = _pending_state_path(base)
    _atomic_write_json(
        state_path,
        {
            "package_path": str(package.resolve()),
            "version": target_version,
            "backup_path": str(backup_path.resolve()),
            "affected_paths": affected,
            "started_at": int(time.time()),
        },
    )

    try:
        _status(status_callback, f"Применяю обновление {target_version}…")
        for rel, data in staged.items():
            dest = base / Path(*PurePosixPath(rel).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".tam-update.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
        for rel in delete:
            dest = base / Path(*PurePosixPath(rel).parts)
            if dest.exists():
                if not dest.is_file():
                    raise UpdateError(f"Нельзя удалить каталог через delete: {rel}")
                dest.unlink()
    except Exception:
        try:
            _restore_backup(base, backup_path)
            state_path.unlink(missing_ok=True)
            backup_path.unlink(missing_ok=True)
        finally:
            raise

    return UpdateSession(package, target_version, backup_path, affected, installed)


def _append_update_history(base_dir: Path, payload: dict) -> None:
    path = base_dir / UPDATE_HISTORY_NAME
    record = {"timestamp": int(time.time()), **dict(payload or {})}
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


def read_update_history(base_dir: str | Path, limit: int = 100) -> list[dict]:
    path = Path(base_dir) / UPDATE_HISTORY_NAME
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    result = []
    for line in reversed(lines[-max(1, int(limit)):]):
        try:
            item = json.loads(line)
        except Exception:
            continue
        if isinstance(item, dict): result.append(item)
    return result


def last_rollback_info(base_dir: str | Path) -> dict:
    base = Path(base_dir)
    path = base / "backups" / ROLLBACK_LAST_NAME
    if not path.is_file():
        return {"available": False}
    previous_version = ""
    try:
        with zipfile.ZipFile(path, "r") as archive:
            if f"files/{VERSION_FILE}" in archive.namelist():
                raw = json.loads(archive.read(f"files/{VERSION_FILE}").decode("utf-8"))
                previous_version = str(raw.get("version", "") or "")
    except Exception:
        pass
    return {
        "available": True,
        "path": str(path),
        "previous_version": previous_version,
        "size": path.stat().st_size,
        "mtime": int(path.stat().st_mtime),
    }


def schedule_last_rollback(base_dir: str | Path) -> Path:
    base = Path(base_dir)
    info = last_rollback_info(base)
    if not info.get("available"):
        raise UpdateError("Нет сохранённой предыдущей версии для отката")
    marker = base / ROLLBACK_LAST_PENDING_NAME
    _atomic_write_json(marker, {"requested_at": int(time.time())})
    return marker


def apply_pending_last_rollback(base_dir: str | Path) -> dict | None:
    base = Path(base_dir)
    marker = base / ROLLBACK_LAST_PENDING_NAME
    if not marker.is_file():
        return None
    backup = base / "backups" / ROLLBACK_LAST_NAME
    info = last_rollback_info(base)
    if not backup.is_file():
        marker.unlink(missing_ok=True)
        raise UpdateError("Запрошен откат, но rollback-backup не найден")
    before = current_version(base)
    _restore_backup(base, backup)
    after = current_version(base)
    backup.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    _append_update_history(base, {
        "action": "rollback",
        "from_version": before,
        "to_version": after,
        "status": "success",
    })
    return {"from_version": before, "to_version": after, "previous_version": info.get("previous_version", "")}


def finalize_update(base_dir: str | Path, session: UpdateSession) -> None:
    base = Path(base_dir)
    # Everything before removing the pending marker is still recoverable on the
    # next launch because the pending rollback ZIP exists.
    write_current_version(base, session.version)
    pending_state = _pending_state_path(base)
    pending_state.unlink(missing_ok=True)  # commit point

    # From this point the update has already passed smoke tests and is committed.
    # Housekeeping must never turn a good update into a rollback request.
    last = base / "backups" / ROLLBACK_LAST_NAME
    try:
        last.parent.mkdir(parents=True, exist_ok=True)
        if last.exists():
            last.unlink()
        if session.backup_path.exists():
            os.replace(session.backup_path, last)
    except Exception:
        pass
    try:
        clear_failed_marker(session.package_path)
        _append_update_history(base, {
            "action": "update",
            "from_version": session.previous_version,
            "to_version": session.version,
            "package": session.package_path.name,
            "status": "success",
        })
        session.package_path.unlink(missing_ok=True)
    except Exception:
        # A stale already-applied ZIP is removed automatically on the next start.
        pass


def rollback_update(base_dir: str | Path, session: UpdateSession) -> None:
    base = Path(base_dir)
    _restore_backup(base, session.backup_path)
    _pending_state_path(base).unlink(missing_ok=True)
    session.backup_path.unlink(missing_ok=True)
    # Deliberately keep the update ZIP for diagnostics/retry.


def _failed_marker_path(package_path: Path) -> Path:
    return package_path.with_name(package_path.name + ".failed.json")


def mark_update_failed(package_path: str | Path, error: str) -> None:
    package = Path(package_path)
    if not package.exists():
        return
    try:
        digest = _sha256_file(package)
        _atomic_write_json(
            _failed_marker_path(package),
            {"sha256": digest, "error": str(error), "failed_at": int(time.time())},
        )
    except Exception:
        pass


def clear_failed_marker(package_path: str | Path) -> None:
    _failed_marker_path(Path(package_path)).unlink(missing_ok=True)


def package_is_marked_failed(package_path: str | Path) -> bool:
    package = Path(package_path)
    marker = _failed_marker_path(package)
    if not package.exists() or not marker.exists():
        return False
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
        return str(payload.get("sha256", "")) == _sha256_file(package)
    except Exception:
        return False
