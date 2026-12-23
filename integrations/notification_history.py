from __future__ import annotations
import json
import os
import shutil
import threading
import time
from pathlib import Path

LEVELS = {"info": 0, "warning": 1, "error": 2}

class NotificationHistory:
    def __init__(self, path: str | Path, *, max_records: int = 2000) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_records = max(100, int(max_records))
        self._lock = threading.RLock()

    @property
    def _backup_path(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".bak")

    @staticmethod
    def _read_file(path: Path) -> list[dict]:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("notification history root must be a list")
        return [item for item in raw if isinstance(item, dict)]

    def _read(self) -> list[dict]:
        for candidate in (self.path, self._backup_path):
            if not candidate.is_file():
                continue
            try:
                return self._read_file(candidate)
            except (OSError, json.JSONDecodeError, ValueError):
                continue
        return []

    def _write(self, items: list[dict]) -> None:
        data = list(items[-self.max_records:])
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if self.path.is_file():
            try:
                # Only preserve a known-good main file. A malformed file must
                # not overwrite the last usable backup.
                self._read_file(self.path)
                backup_tmp = self._backup_path.with_suffix(
                    self._backup_path.suffix + ".tmp"
                )
                shutil.copy2(self.path, backup_tmp)
                os.replace(backup_tmp, self._backup_path)
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        os.replace(tmp, self.path)

    def add(self, title, message, level="info") -> dict:
        level = str(level or "info").lower()
        if level not in LEVELS:
            level = "info"
        item = {
            "id": f"{time.time_ns()}",
            "created_at": time.time(),
            "title": str(title),
            "message": str(message),
            "level": level,
            "read": False,
        }
        with self._lock:
            items = self._read()
            items.append(item)
            self._write(items)
        return item

    def list(self, *, level="all", unread_only=False, limit=500) -> list[dict]:
        with self._lock:
            items = self._read()
        if level in LEVELS:
            items = [i for i in items if i.get("level") == level]
        if unread_only:
            items = [i for i in items if not i.get("read", False)]
        return list(reversed(items[-max(1, int(limit)):]))

    def unread_count(self) -> int:
        with self._lock:
            return sum(1 for i in self._read() if not i.get("read", False))

    def mark_all_read(self) -> None:
        with self._lock:
            items = self._read()
            for item in items:
                item["read"] = True
            self._write(items)

    def clear(self) -> None:
        with self._lock:
            self._write([])
