from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path


class RuntimeMetricsStore:
    def __init__(self, path: str | Path, *, max_lines: int = 20000) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_lines = max(1000, int(max_lines))
        self._lock = threading.RLock()

    def append(self, record: dict) -> None:
        payload = dict(record or {})
        payload.setdefault("finished_at", time.time())
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def load_recent(self, *, hours: float = 168, limit: int = 5000) -> list[dict]:
        cutoff = time.time() - max(0.0, float(hours)) * 3600
        limit = max(1, int(limit))
        if not self.path.is_file():
            return []
        with self._lock:
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return []
        result = []
        for line in reversed(lines):
            if len(result) >= limit:
                break
            try:
                item = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            try:
                epoch = float(item.get("finished_at", 0) or 0)
            except (TypeError, ValueError):
                epoch = 0.0
            if epoch and epoch < cutoff:
                break
            result.append(item)
        result.reverse()
        return result

    @staticmethod
    def _percentile(values: list[float], percentile: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(float(v) for v in values)
        if len(ordered) == 1:
            return ordered[0]
        index = (len(ordered) - 1) * max(0.0, min(1.0, percentile))
        lower = int(math.floor(index))
        upper = int(math.ceil(index))
        if lower == upper:
            return ordered[lower]
        fraction = index - lower
        return ordered[lower] * (1 - fraction) + ordered[upper] * fraction

    def aggregate(self, *, hours: float = 24) -> dict:
        items = self.load_recent(hours=hours, limit=self.max_lines)
        by_kind = {}
        for item in items:
            kind = str(item.get("kind", "") or "other")
            bucket = by_kind.setdefault(kind, {"durations": [], "states": {}})
            try:
                bucket["durations"].append(max(0.0, float(item.get("duration", 0) or 0)))
            except (TypeError, ValueError):
                pass
            state = str(item.get("state", "") or "unknown")
            bucket["states"][state] = bucket["states"].get(state, 0) + 1

        rows = []
        for kind, bucket in by_kind.items():
            durations = bucket["durations"]
            total = sum(bucket["states"].values())
            success = sum(bucket["states"].get(key, 0) for key in ("success", "preview", "not_due"))
            rows.append({
                "kind": kind,
                "total": total,
                "success": success,
                "errors": max(0, total - success),
                "success_rate": (success / total * 100.0) if total else 0.0,
                "average_seconds": (sum(durations) / len(durations)) if durations else 0.0,
                "p95_seconds": self._percentile(durations, 0.95),
                "max_seconds": max(durations) if durations else 0.0,
                "states": dict(bucket["states"]),
            })
        rows.sort(key=lambda item: (-item["total"], item["kind"]))
        return {"hours": float(hours), "total": len(items), "rows": rows}

    def prune(self, *, keep_days: float = 14, max_lines: int | None = None) -> int:
        keep_seconds = max(1.0, float(keep_days)) * 86400
        cutoff = time.time() - keep_seconds
        max_lines = self.max_lines if max_lines is None else max(1000, int(max_lines))
        items = self.load_recent(hours=max(24, keep_days * 24), limit=max_lines * 2)
        kept = []
        for item in items:
            try:
                if float(item.get("finished_at", 0) or 0) >= cutoff:
                    kept.append(item)
            except (TypeError, ValueError):
                continue
        kept = kept[-max_lines:]
        with self._lock:
            before = 0
            if self.path.is_file():
                try:
                    before = len(self.path.read_text(encoding="utf-8").splitlines())
                except OSError:
                    before = 0
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                "".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n" for item in kept),
                encoding="utf-8",
            )
            tmp.replace(self.path)
        return max(0, before - len(kept))
