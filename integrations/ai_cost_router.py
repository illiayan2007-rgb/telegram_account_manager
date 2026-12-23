from __future__ import annotations

import asyncio
import json
import math
import threading
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any


OPENROUTER_FREE_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_FREE_MODEL = "openrouter/free"
OLLAMA_URL = "http://127.0.0.1:11434/v1/chat/completions"
OLLAMA_MODEL = "qwen3:4b"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_MODEL = "gemini-2.5-flash-lite"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return float(default)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _estimate_tokens_from_text(text: str) -> int:
    # A conservative approximation for mixed Cyrillic/Latin Telegram text.
    # It is only used when a provider does not return usage metadata.
    return max(1, int(math.ceil(len(str(text or "")) / 3.0)))


def _estimate_message_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for item in messages:
        total += 5  # role/message framing
        total += _estimate_tokens_from_text(item.get("content", ""))
    return max(1, total + 3)


def _extract_reply(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        return ""
    message = (choices[0] or {}).get("message") or {}
    content = message.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if text:
                    parts.append(str(text))
        return "".join(parts).strip()
    return str(content or "").strip()


def _usage_from_payload(payload: dict[str, Any], messages: list[dict[str, Any]], reply: str) -> tuple[int, int]:
    usage = payload.get("usage") or {}
    input_tokens = (
        usage.get("prompt_tokens")
        or usage.get("input_tokens")
        or usage.get("promptTokenCount")
        or 0
    )
    output_tokens = (
        usage.get("completion_tokens")
        or usage.get("output_tokens")
        or usage.get("candidatesTokenCount")
        or 0
    )
    input_tokens = _safe_int(input_tokens, 0)
    output_tokens = _safe_int(output_tokens, 0)
    if input_tokens <= 0:
        input_tokens = _estimate_message_tokens(messages)
    if output_tokens <= 0:
        output_tokens = _estimate_tokens_from_text(reply)
    return input_tokens, output_tokens


class AICostRouter:
    """OpenAI-compatible AI router optimized for zero/low cost.

    Auto mode order:
      1) OpenRouter free router
      2) local Ollama
      3) explicitly enabled cheap paid fallback

    Statistics are persisted separately from config so updates do not overwrite them.
    """

    def __init__(self, app, stats_path: str | Path):
        self.app = app
        self.stats_path = Path(stats_path)
        self._lock = threading.RLock()
        self._paid_reserved_usd = 0.0
        self._stats = self._load_stats()

    @property
    def config(self) -> dict[str, Any]:
        return self.app.config_data

    def _load_stats(self) -> dict[str, Any]:
        if not self.stats_path.exists():
            return {"schema_version": 1, "days": {}, "months": {}}
        try:
            raw = json.loads(self.stats_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("invalid AI usage root")
            raw.setdefault("schema_version", 1)
            raw.setdefault("days", {})
            raw.setdefault("months", {})
            return raw
        except Exception:
            return {"schema_version": 1, "days": {}, "months": {}}

    @staticmethod
    def _empty_bucket() -> dict[str, Any]:
        return {
            "requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "providers": {},
        }

    def _save_stats_locked(self) -> None:
        self.stats_path.parent.mkdir(parents=True, exist_ok=True)
        # Keep daily history compact. Month aggregates are intentionally retained.
        days = self._stats.setdefault("days", {})
        if len(days) > 90:
            for key in sorted(days)[:-90]:
                days.pop(key, None)
        temp = self.stats_path.with_suffix(self.stats_path.suffix + ".tmp")
        temp.write_text(json.dumps(self._stats, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(self.stats_path)

    def _record_usage(self, provider: str, input_tokens: int, output_tokens: int, cost_usd: float) -> None:
        now = datetime.now()
        day_key = now.strftime("%Y-%m-%d")
        month_key = now.strftime("%Y-%m")
        with self._lock:
            for group_name, key in (("days", day_key), ("months", month_key)):
                group = self._stats.setdefault(group_name, {})
                bucket = group.setdefault(key, self._empty_bucket())
                bucket["requests"] = _safe_int(bucket.get("requests"), 0) + 1
                bucket["input_tokens"] = _safe_int(bucket.get("input_tokens"), 0) + max(0, int(input_tokens))
                bucket["output_tokens"] = _safe_int(bucket.get("output_tokens"), 0) + max(0, int(output_tokens))
                bucket["cost_usd"] = round(_safe_float(bucket.get("cost_usd"), 0.0) + max(0.0, float(cost_usd)), 8)
                providers = bucket.setdefault("providers", {})
                p = providers.setdefault(provider, self._empty_bucket())
                p["requests"] = _safe_int(p.get("requests"), 0) + 1
                p["input_tokens"] = _safe_int(p.get("input_tokens"), 0) + max(0, int(input_tokens))
                p["output_tokens"] = _safe_int(p.get("output_tokens"), 0) + max(0, int(output_tokens))
                p["cost_usd"] = round(_safe_float(p.get("cost_usd"), 0.0) + max(0.0, float(cost_usd)), 8)
            self._save_stats_locked()

    def summary(self) -> dict[str, Any]:
        now = datetime.now()
        day_key = now.strftime("%Y-%m-%d")
        month_key = now.strftime("%Y-%m")
        with self._lock:
            day = dict(self._stats.get("days", {}).get(day_key, self._empty_bucket()))
            month = dict(self._stats.get("months", {}).get(month_key, self._empty_bucket()))
            month["reserved_cost_usd"] = round(self._paid_reserved_usd, 8)
        return {"day": day, "month": month}

    def reset_statistics(self) -> None:
        with self._lock:
            self._stats = {"schema_version": 1, "days": {}, "months": {}}
            self._paid_reserved_usd = 0.0
            self._save_stats_locked()

    def configured_providers(self) -> list[str]:
        cfg = self.config
        mode = str(cfg.get("ai_provider_mode", "auto") or "auto").lower()
        if mode == "custom":
            if str(cfg.get("ai_api_url", "") or "").strip() and str(cfg.get("ai_model", "") or "").strip():
                return ["custom"]
            return []
        result: list[str] = []
        if cfg.get("ai_free_openrouter_enabled", True) and str(cfg.get("ai_openrouter_api_key", "") or "").strip():
            result.append("openrouter_free")
        if cfg.get("ai_local_enabled", True):
            result.append("ollama_local")
        if cfg.get("ai_paid_fallback_enabled", False) and str(cfg.get("ai_paid_api_key", "") or "").strip():
            result.append("cheap_paid")
        return result

    def is_configured(self) -> bool:
        return bool(self.configured_providers())

    def _provider_specs(self) -> list[dict[str, Any]]:
        cfg = self.config
        mode = str(cfg.get("ai_provider_mode", "auto") or "auto").lower()
        max_tokens = max(16, min(512, _safe_int(cfg.get("ai_max_output_tokens", 80), 80)))
        if mode == "custom":
            url = str(cfg.get("ai_api_url", "") or "").strip()
            model = str(cfg.get("ai_model", "") or "").strip()
            if not url or not model:
                return []
            return [{
                "id": "custom",
                "label": "Пользовательский API",
                "url": url,
                "model": model,
                "api_key": str(cfg.get("ai_api_key", "") or "").strip(),
                "input_price": max(0.0, _safe_float(cfg.get("ai_custom_input_price_per_million", 0.0), 0.0)),
                "output_price": max(0.0, _safe_float(cfg.get("ai_custom_output_price_per_million", 0.0), 0.0)),
                "paid": bool(_safe_float(cfg.get("ai_custom_input_price_per_million", 0.0), 0.0) or _safe_float(cfg.get("ai_custom_output_price_per_million", 0.0), 0.0)),
                "max_tokens": max_tokens,
                "timeout": max(3, _safe_int(cfg.get("ai_request_timeout_seconds", 20), 20)),
            }]

        specs: list[dict[str, Any]] = []
        if cfg.get("ai_free_openrouter_enabled", True):
            key = str(cfg.get("ai_openrouter_api_key", "") or "").strip()
            if key:
                specs.append({
                    "id": "openrouter_free",
                    "label": "OpenRouter FREE",
                    "url": str(cfg.get("ai_openrouter_url", OPENROUTER_FREE_URL) or OPENROUTER_FREE_URL).strip(),
                    "model": str(cfg.get("ai_openrouter_free_model", OPENROUTER_FREE_MODEL) or OPENROUTER_FREE_MODEL).strip(),
                    "api_key": key,
                    "input_price": 0.0,
                    "output_price": 0.0,
                    "paid": False,
                    "max_tokens": max_tokens,
                    "timeout": max(3, _safe_int(cfg.get("ai_request_timeout_seconds", 20), 20)),
                })
        if cfg.get("ai_local_enabled", True):
            specs.append({
                "id": "ollama_local",
                "label": "Ollama локально",
                "url": str(cfg.get("ai_local_url", OLLAMA_URL) or OLLAMA_URL).strip(),
                "model": str(cfg.get("ai_local_model", OLLAMA_MODEL) or OLLAMA_MODEL).strip(),
                "api_key": "",
                "input_price": 0.0,
                "output_price": 0.0,
                "paid": False,
                "max_tokens": max_tokens,
                # Local failure should not stall the entire fallback chain for long.
                "timeout": max(2, min(30, _safe_int(cfg.get("ai_local_timeout_seconds", 8), 8))),
            })
        if cfg.get("ai_paid_fallback_enabled", False):
            key = str(cfg.get("ai_paid_api_key", "") or "").strip()
            if key:
                specs.append({
                    "id": "cheap_paid",
                    "label": "Дешёвый fallback",
                    "url": str(cfg.get("ai_paid_api_url", GEMINI_URL) or GEMINI_URL).strip(),
                    "model": str(cfg.get("ai_paid_model", GEMINI_MODEL) or GEMINI_MODEL).strip(),
                    "api_key": key,
                    "input_price": max(0.0, _safe_float(cfg.get("ai_paid_input_price_per_million", 0.10), 0.10)),
                    "output_price": max(0.0, _safe_float(cfg.get("ai_paid_output_price_per_million", 0.40), 0.40)),
                    "paid": True,
                    "max_tokens": max_tokens,
                    "timeout": max(3, _safe_int(cfg.get("ai_request_timeout_seconds", 20), 20)),
                })
        return specs

    def _current_month_cost_locked(self) -> float:
        key = datetime.now().strftime("%Y-%m")
        bucket = self._stats.get("months", {}).get(key, {})
        return max(0.0, _safe_float(bucket.get("cost_usd", 0.0), 0.0))

    def _reserve_paid(self, spec: dict[str, Any], estimated_input_tokens: int) -> tuple[bool, float, str]:
        if not spec.get("paid"):
            return True, 0.0, ""
        budget = max(0.0, _safe_float(self.config.get("ai_monthly_budget_usd", 3.0), 3.0))
        estimate = (
            max(0, int(estimated_input_tokens)) * float(spec.get("input_price", 0.0))
            + max(0, int(spec.get("max_tokens", 80))) * float(spec.get("output_price", 0.0))
        ) / 1_000_000.0
        with self._lock:
            current = self._current_month_cost_locked()
            if budget <= 0:
                return False, 0.0, "платные AI-запросы запрещены месячным бюджетом $0"
            if current + self._paid_reserved_usd + estimate > budget + 1e-12:
                return False, 0.0, f"месячный AI-бюджет ${budget:.2f} исчерпан/зарезервирован"
            self._paid_reserved_usd += estimate
        return True, estimate, ""

    def _release_paid_reservation(self, amount: float) -> None:
        if amount <= 0:
            return
        with self._lock:
            self._paid_reserved_usd = max(0.0, self._paid_reserved_usd - float(amount))

    @staticmethod
    def _request_sync(spec: dict[str, Any], messages: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        payload = {
            "model": spec["model"],
            "messages": messages,
            "max_tokens": int(spec.get("max_tokens", 80)),
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        key = str(spec.get("api_key", "") or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(spec["url"], data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=float(spec.get("timeout", 20))) as response:
            raw = response.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        reply = _extract_reply(data)
        if not reply:
            raise RuntimeError("провайдер вернул пустой ответ")
        return reply, data

    @staticmethod
    def _format_http_error(exc: urllib.error.HTTPError) -> str:
        try:
            details = exc.read(500).decode("utf-8", errors="replace").strip()
        except Exception:
            details = ""
        return f"HTTP {exc.code}" + (f": {details}" if details else "")

    async def generate(self, prompt_text: str, system_prompt: str, history: list[dict[str, Any]] | None = None) -> tuple[str | None, str | None]:
        system = system_prompt or "Ти звичайний користувач Telegram. Відповідай коротко та природно."
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": prompt_text})
        estimated_input = _estimate_message_tokens(messages)
        specs = self._provider_specs()
        if not specs:
            return None, "AI не настроен: нет доступного провайдера"

        errors: list[str] = []
        for spec in specs:
            reserved = 0.0
            allowed, reserved, budget_error = self._reserve_paid(spec, estimated_input)
            if not allowed:
                errors.append(f"{spec['label']}: {budget_error}")
                continue
            try:
                reply, payload = await asyncio.to_thread(self._request_sync, spec, messages)
                input_tokens, output_tokens = _usage_from_payload(payload, messages, reply)
                cost = (
                    input_tokens * float(spec.get("input_price", 0.0))
                    + output_tokens * float(spec.get("output_price", 0.0))
                ) / 1_000_000.0
                self._record_usage(spec["id"], input_tokens, output_tokens, cost)
                try:
                    self.app.log(
                        f"🤖 AI: {spec['label']} · {input_tokens}+{output_tokens} ток."
                        + (f" · ~${cost:.6f}" if cost > 0 else " · $0")
                    )
                except Exception:
                    pass
                return reply, None
            except urllib.error.HTTPError as exc:
                errors.append(f"{spec['label']}: {self._format_http_error(exc)}")
            except urllib.error.URLError as exc:
                errors.append(f"{spec['label']}: сеть недоступна ({exc.reason})")
            except Exception as exc:
                errors.append(f"{spec['label']}: {exc}")
            finally:
                self._release_paid_reservation(reserved)

        return None, "AI недоступен по всей цепочке: " + " | ".join(errors[-3:])

    async def test(self) -> dict[str, Any]:
        prompt = "Ответь одним словом: OK"
        reply, error = await self.generate(
            prompt,
            "Это техническая проверка подключения. Ответь только словом OK.",
            history=None,
        )
        if error:
            return {"ok": False, "error": error, "reply": ""}
        return {"ok": True, "error": "", "reply": str(reply or "")}
