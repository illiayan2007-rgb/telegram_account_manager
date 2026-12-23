from __future__ import annotations

import json
import os
import shutil
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Iterable

DEFAULT_STATE_FILES = (
    "config.json",
    "autopilot-schedule.json",
    "contact-queue.json",
    "group-join-queue.json",
    "ai-managed-dialogs.json",
    "account-ledger.json",
)

PENDING_RESTORE_NAME = ".state_restore_pending.zip"


def _safe_member_name(value: str) -> str:
    value = str(value or "").replace("\\", "/").strip()
    pure = PurePosixPath(value)
    if (
        not value
        or value.startswith("/")
        or pure.is_absolute()
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise ValueError(f"Unsafe snapshot path: {value!r}")
    return pure.as_posix()


class RuntimeStateSnapshotManager:
    """Small state snapshots: no Session files and no heavy exports."""

    def __init__(
        self,
        base_dir: str | Path,
        *,
        directory_name: str = "state_snapshots",
        files: Iterable[str] = DEFAULT_STATE_FILES,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.snapshot_dir = self.base_dir / directory_name
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.files = tuple(_safe_member_name(name) for name in files)

    def list_snapshots(self) -> list[Path]:
        return sorted(
            self.snapshot_dir.glob("state_*.zip"),
            key=lambda path: path.stat().st_mtime if path.exists() else 0,
            reverse=True,
        )

    def create_snapshot(self, *, reason: str = "automatic", retention: int = 10) -> Path:
        retention = max(1, min(100, int(retention)))
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_reason = "".join(
            ch if ch.isalnum() or ch in "-_" else "_"
            for ch in str(reason or "automatic")
        )[:40]
        target = self.snapshot_dir / f"state_{stamp}_{safe_reason}.zip"
        # Two saves in the same second must not overwrite a previous snapshot.
        if target.exists():
            target = self.snapshot_dir / f"state_{stamp}_{safe_reason}_{time.time_ns() % 1_000_000_000:09d}.zip"
        tmp = target.with_suffix(".tmp.zip")

        manifest = {
            "schema_version": 1,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "reason": str(reason),
            "files": [],
        }

        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for rel in self.files:
                source = self.base_dir / Path(*PurePosixPath(rel).parts)
                if not source.is_file():
                    continue
                data = source.read_bytes()
                archive.writestr(f"state/{rel}", data)
                manifest["files"].append(rel)
            archive.writestr(
                "snapshot_manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            )

        os.replace(tmp, target)
        self.prune(retention)
        return target

    def prune(self, retention: int = 10) -> int:
        retention = max(1, min(100, int(retention)))
        snapshots = self.list_snapshots()
        removed = 0
        for path in snapshots[retention:]:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def validate_snapshot(self, snapshot_path: str | Path) -> dict:
        path = Path(snapshot_path)
        if not path.is_file():
            raise FileNotFoundError(path)
        with zipfile.ZipFile(path, "r") as archive:
            raw = json.loads(archive.read("snapshot_manifest.json").decode("utf-8"))
            if int(raw.get("schema_version", 0) or 0) != 1:
                raise ValueError("Unsupported state snapshot schema")
            files = [_safe_member_name(item) for item in raw.get("files", [])]
            if len(set(files)) != len(files):
                raise ValueError("Duplicate snapshot entry")
            for rel in files:
                if rel not in DEFAULT_STATE_FILES:
                    raise ValueError(f"File is not an allowed state file: {rel}")
                member = f"state/{rel}"
                if member not in archive.namelist():
                    raise ValueError(f"Snapshot file missing: {rel}")
                if not isinstance(json.loads(archive.read(member).decode("utf-8")), dict):
                    raise ValueError(f"Invalid JSON state data: {rel}")
            raw["files"] = files
            return raw

    def schedule_restore(self, snapshot_path: str | Path) -> Path:
        source = Path(snapshot_path)
        self.validate_snapshot(source)
        pending = self.base_dir / PENDING_RESTORE_NAME
        tmp = pending.with_suffix(".tmp.zip")
        shutil.copy2(source, tmp)
        os.replace(tmp, pending)
        return pending


def apply_pending_state_restore(base_dir: str | Path) -> list[str]:
    """Apply a user-scheduled state restore before main.py starts."""
    base = Path(base_dir)
    pending = base / PENDING_RESTORE_NAME
    if not pending.is_file():
        return []

    manager = RuntimeStateSnapshotManager(base)
    manager.validate_snapshot(pending)
    restored = []

    with zipfile.ZipFile(pending, "r") as archive:
        manifest = json.loads(
            archive.read("snapshot_manifest.json").decode("utf-8")
        )
        for value in manifest.get("files", []):
            rel = _safe_member_name(value)
            data = archive.read(f"state/{rel}")
            target = base / Path(*PurePosixPath(rel).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".state-restore.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            restored.append(rel)

    pending.unlink(missing_ok=True)
    return restored
