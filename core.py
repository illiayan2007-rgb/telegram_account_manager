import asyncio
import hashlib
import random
import re
import secrets
import socket
import ssl
import threading
import time
import json
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote, urlparse

import socks

from config import (
    BASE_DIR, AVATARS_DIR, CONFIG_FILE,
    api_from_client_profile, api_profile_for_client, assess_client_profile,
    client_profile_from_legacy, client_profile_signature,
    fingerprint_from_client_profile, generate_client_profile,
    generate_random_fingerprint, normalize_client_type, process_spintax, save_json,
    detect_country_by_phone, get_localized_name, get_profile_pack,
    choose_profile_gender, infer_profile_gender, normalize_profile_gender,
    generate_username_candidates, select_profile_avatar_set, avatar_sets_for_profile,
    canonical_session_reference, session_artifact_paths, session_base_path,
    country_iso_code,
)

try:
    __import__("opentele.td")
    __import__("opentele.api")
    OPENTELE_AVAILABLE = True
except Exception:
    OPENTELE_AVAILABLE = False

from integrations.ai_cost_router import AICostRouter
from tam.domain.outbound import outbound_verdict

from telethon import TelegramClient, functions, types, events
from telethon.errors import (
    ApiIdInvalidError,
    AuthKeyUnregisteredError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PeerFloodError,
    SessionPasswordNeededError,
    SessionExpiredError,
    SessionRevokedError,
    UserDeactivatedBanError,
    UserDeactivatedError,
    UsernameOccupiedError,
    UsernameInvalidError
)

ACCOUNT_STATUS_ERRORS = (
    ApiIdInvalidError,
    AuthKeyUnregisteredError,
    ConnectionError,
    FloodWaitError,
    OSError,
    PeerFloodError,
    SessionExpiredError,
    SessionRevokedError,
    TimeoutError,
    UserDeactivatedBanError,
    UserDeactivatedError,
)

SESSION_TERMINAL_ERRORS = (
    AuthKeyUnregisteredError,
    SessionExpiredError,
    SessionRevokedError,
    UserDeactivatedBanError,
    UserDeactivatedError,
)

TWOFA_PASSWORD_ERRORS = (PasswordHashInvalidError,)

class BackgroundWorker:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._start_loop, daemon=True)
        self.thread.start()

    def _start_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

bg_worker = BackgroundWorker()

def format_proxy_string(proxy_dict):
    if not proxy_dict: return None
    t = proxy_dict.get("type", "socks5").lower()
    h = proxy_dict.get("host", "")
    p = proxy_dict.get("port", "")
    u = proxy_dict.get("user", "")
    pwd = proxy_dict.get("password", "")
    if not h or not p: return None
    host_text = f"[{h}]" if ":" in str(h) and not str(h).startswith("[") else str(h)
    auth = f"{quote(str(u), safe='')}:{quote(str(pwd), safe='')}@" if u and pwd else ""
    return f"{t}://{auth}{host_text}:{p}"


def proxy_route_mode(proxy_dict):
    mode = str((proxy_dict or {}).get("account_route_mode", "exclusive") or "exclusive")
    return mode if mode in {"exclusive", "sticky_gateway"} else "exclusive"


def render_proxy_route(proxy_dict, session_token=""):
    """Render one stable account route without exposing credentials elsewhere."""
    if not proxy_dict:
        return None
    if proxy_route_mode(proxy_dict) != "sticky_gateway":
        return format_proxy_string(proxy_dict)
    template = str(proxy_dict.get("sticky_route_template", "") or "").strip()
    if "{session}" not in template:
        return None
    token = re.sub(r"[^A-Za-z0-9]", "", str(session_token or ""))[:32]
    if not token:
        return None
    return template.replace("{session}", token)


def render_proxy_rotation_url(proxy_dict, session_token=""):
    template = str(
        (proxy_dict or {}).get("sticky_rotation_url_template", "")
        or (proxy_dict or {}).get("rotation_url", "")
        or ""
    ).strip()
    if not template:
        return ""
    token = re.sub(r"[^A-Za-z0-9]", "", str(session_token or ""))[:32]
    if "{session}" in template:
        if not token:
            return ""
        template = template.replace("{session}", token)
    return template


def proxy_route_signature(proxy_url):
    return hashlib.sha256(str(proxy_url or "").encode("utf-8")).hexdigest()[:20]


def new_proxy_session_token():
    return secrets.token_hex(8)

def parse_proxy_universal(proxy_str):
    if not proxy_str or not str(proxy_str).strip(): return None
    p = str(proxy_str).strip()
    try:
        if "://" in p:
            u = urlparse(p)
            if u.scheme.lower() not in {'socks5', 'socks4', 'http'}:
                return None
            port = int(u.port)
            if not u.hostname or not 1 <= port <= 65535:
                return None
            ptype = {'socks5': 2, 'socks4': 1, 'http': 3}[u.scheme.lower()]
            return {
                'proxy_type': ptype,
                'addr': u.hostname,
                'port': port,
                'username': unquote(u.username) if u.username else None,
                'password': unquote(u.password) if u.password else None
            }
    except (TypeError, ValueError):
        pass
    return None

def trigger_ip_rotation(rotation_url):
    if not rotation_url:
        return False
    normalized_url = str(rotation_url).strip()
    parsed_url = urlparse(normalized_url)
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.netloc:
        return False
    try:
        req = urllib.request.Request(normalized_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12):
            return True
    except (OSError, ValueError, urllib.error.URLError):
        return False

def test_proxy_route(proxy_dict, timeout=12):
    """Проверить полный SOCKS/HTTP-маршрут до Telegram DC.

    Обычный TCP connect к host:port показывает только доступность шлюза.
    Здесь выполняется авторизация на proxy и соединение через него к Telegram.
    """
    proxy_str = (
        str(proxy_dict).strip()
        if isinstance(proxy_dict, str)
        else format_proxy_string(proxy_dict)
    )
    parsed = parse_proxy_universal(proxy_str)
    if not proxy_str or parsed is None:
        raise ValueError("Прокси заполнен некорректно")

    proxy_types = {
        1: socks.SOCKS4,
        2: socks.SOCKS5,
        3: socks.HTTP,
    }
    proxy_type = proxy_types.get(int(parsed["proxy_type"]))
    if proxy_type is None:
        raise ValueError("Неподдерживаемый тип прокси")

    sock = socks.socksocket(socket.AF_INET, socket.SOCK_STREAM)
    sock.set_proxy(
        proxy_type,
        parsed["addr"],
        int(parsed["port"]),
        rdns=True,
        username=parsed.get("username"),
        password=parsed.get("password")
    )
    sock.settimeout(max(1, float(timeout)))
    started = time.monotonic()
    try:
        sock.connect(("149.154.167.51", 443))
        return max(1, int((time.monotonic() - started) * 1000))
    finally:
        sock.close()


COUNTRY_GEO_CODES = {
    "🇺🇦 Украина": {"UA"},
    "🇨🇴 Колумбия": {"CO"},
    "🇮🇩 Индонезия": {"ID"},
    "🇵🇱 Польша": {"PL"},
    "🇰🇿 Казахстан": {"KZ"},
    "🇷🇺 Россия": {"RU"},
    "🇰🇿/🇷🇺 СНГ": {"KZ", "RU"},
    "🇺🇸 США": {"US"},
    "🇧🇷 Бразилия": {"BR"},
    "🇻🇳 Вьетнам": {"VN"},
    "🇬🇧 Великобритания": {"GB"},
    "🇩🇪 Германия": {"DE"},
    "🇲🇩 Молдова": {"MD"},
    "🇨🇦 Канада": {"CA"},
}

COUNTRY_NAME_ALIASES = {
    "UA": {"ukraine", "украина", "ukraina"},
    "CO": {"colombia", "колумбия"},
    "ID": {"indonesia", "индонезия"},
    "PL": {"poland", "польша", "polska"},
    "KZ": {"kazakhstan", "казахстан"},
    "RU": {"russia", "russian federation", "россия"},
    "US": {"united states", "united states of america", "usa", "сша"},
    "BR": {"brazil", "бразилия", "brasil"},
    "VN": {"vietnam", "viet nam", "вьетнам"},
    "GB": {"united kingdom", "great britain", "uk", "великобритания"},
    "DE": {"germany", "deutschland", "германия"},
    "MD": {"moldova", "republic of moldova", "молдова"},
    "CA": {"canada", "канада"},
}


def country_matches_expected_geo(expected_label, country_name="", country_code=""):
    """Return whether an observed exit country matches the configured proxy GEO."""
    expected = str(expected_label or "").strip()
    if not expected or expected == "🌐 Другое":
        return True
    allowed = set(COUNTRY_GEO_CODES.get(expected, set()))
    catalog_iso = country_iso_code(expected)
    if catalog_iso:
        allowed.add(catalog_iso)
    if not allowed:
        return False
    observed_code = str(country_code or "").strip().upper()
    if observed_code:
        return observed_code in allowed
    observed_name = str(country_name or "").strip().casefold()
    return any(observed_name in COUNTRY_NAME_ALIASES.get(code, set()) for code in allowed)


class GeoIdentityUnavailableError(ConnectionError):
    """All independent HTTPS GEO providers were unavailable through the route."""


def _decode_chunked_http(payload):
    output = bytearray()
    remaining = payload
    while remaining:
        line, separator, remaining = remaining.partition(b"\r\n")
        if not separator:
            raise ValueError("Некорректный chunked-ответ GEO")
        try:
            size = int(line.split(b";", 1)[0], 16)
        except ValueError as exc:
            raise ValueError("Некорректный размер блока GEO") from exc
        if size == 0:
            return bytes(output)
        if len(remaining) < size + 2:
            raise ValueError("Обрезанный ответ GEO")
        output.extend(remaining[:size])
        remaining = remaining[size + 2:]
    raise ValueError("Ответ GEO не завершён")


def _https_json_through_proxy(parsed_proxy, host, path, timeout):
    proxy_types = {1: socks.SOCKS4, 2: socks.SOCKS5, 3: socks.HTTP}
    raw_sock = socks.socksocket(socket.AF_INET, socket.SOCK_STREAM)
    raw_sock.set_proxy(
        proxy_types[int(parsed_proxy["proxy_type"])],
        parsed_proxy["addr"], int(parsed_proxy["port"]), rdns=True,
        username=parsed_proxy.get("username"), password=parsed_proxy.get("password"),
    )
    raw_sock.settimeout(max(1, float(timeout)))
    tls_sock = None
    try:
        raw_sock.connect((host, 443))
        tls_sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n"
            "Accept: application/json\r\nAccept-Encoding: identity\r\n"
            "User-Agent: TAM-v15.21\r\n\r\n"
        )
        tls_sock.sendall(request.encode("ascii"))
        chunks = []
        received = 0
        while True:
            block = tls_sock.recv(65536)
            if not block:
                break
            chunks.append(block)
            received += len(block)
            if received > 1_000_000:
                raise ValueError("Слишком большой ответ сервиса GEO")
        raw = b"".join(chunks)
    finally:
        try:
            (tls_sock or raw_sock).close()
        except OSError:
            pass
    try:
        headers_raw, payload = raw.split(b"\r\n\r\n", 1)
        header_lines = headers_raw.decode("iso-8859-1").split("\r\n")
        status_code = int(header_lines[0].split()[1])
        headers = {
            key.strip().casefold(): value.strip()
            for line in header_lines[1:] if ":" in line
            for key, value in [line.split(":", 1)]
        }
        if not 200 <= status_code < 300:
            raise ConnectionError(f"GEO HTTP {status_code}")
        if headers.get("transfer-encoding", "").casefold() == "chunked":
            payload = _decode_chunked_http(payload)
        return json.loads(payload.decode("utf-8", errors="strict"))
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Сервис GEO вернул некорректный HTTPS-ответ") from exc


def probe_proxy_identity(proxy_dict, timeout=12):
    """Resolve the real public exit identity using independent HTTPS providers."""
    proxy_str = (
        str(proxy_dict).strip()
        if isinstance(proxy_dict, str)
        else format_proxy_string(proxy_dict)
    )
    parsed = parse_proxy_universal(proxy_str)
    if parsed is None:
        raise ValueError("Прокси заполнен некорректно")
    provider_errors = []
    providers = (
        ("ipwho.is", "/", "ipwho"),
        ("ipapi.co", "/json/", "ipapi"),
    )
    for host, path, provider_name in providers:
        try:
            result = _https_json_through_proxy(parsed, host, path, timeout)
            if provider_name == "ipwho":
                if result.get("success") is False:
                    raise ConnectionError(result.get("message") or "GEO lookup failed")
                identity = {
                    "ip": str(result.get("ip", "")),
                    "country": str(result.get("country", "")),
                    "country_code": str(result.get("country_code", "")).upper(),
                    "region": str(result.get("region", "")),
                }
            else:
                if result.get("error"):
                    raise ConnectionError(result.get("reason") or "GEO lookup failed")
                identity = {
                    "ip": str(result.get("ip", "")),
                    "country": str(result.get("country_name", "")),
                    "country_code": str(result.get("country_code", "")).upper(),
                    "region": str(result.get("region", "")),
                }
            if not identity["ip"] or not identity["country_code"]:
                raise ValueError("Сервис GEO вернул неполные данные")
            identity["provider"] = provider_name
            return identity
        except Exception as exc:
            provider_errors.append(f"{provider_name}: {type(exc).__name__}")
    raise GeoIdentityUnavailableError(
        "оба HTTPS-сервиса GEO недоступны через прокси (" + ", ".join(provider_errors) + ")"
    )

async def generate_ai_reply(prompt_text, api_key, model, url, system_prompt, history=None):
    if not api_key:
        return None, "AI API Key не настроен"
    
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    sys_p = system_prompt or "Ти звичайний користувач Telegram. Відповідай коротко та природно."
    
    messages = [{"role": "system", "content": sys_p}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": prompt_text})

    data = json.dumps({
        "model": model, 
        "messages": messages,
        "max_tokens": 80
    }).encode("utf-8")
    
    def _request():
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as response:
            res = json.loads(response.read().decode())
            return res["choices"][0]["message"]["content"]

    try:
        reply = await asyncio.to_thread(_request)
        reply = str(reply or "").strip()
        if not reply:
            return None, "AI вернул пустой ответ"
        return reply, None
    except urllib.error.HTTPError as exc:
        try:
            details = exc.read(500).decode("utf-8", errors="replace")
        except Exception:
            details = ""
        suffix = f": {details}" if details else ""
        return None, f"AI HTTP {exc.code}{suffix}"
    except Exception as exc:
        return None, f"AI недоступен: {exc}"

class TelegramAuthManager:
    def __init__(self, app):
        self.app = app
        self.last_proxy_rotation = {}
        self._session_locks = {}
        self._clients = {}
        self._persistent_sessions = set()
        self._ai_responder_running = False
        self._ai_responder_future = None
        self._manual_login_future = None
        self._ai_responder_sessions = set()
        self._ai_handlers = {}
        self._ai_reply_windows = {}
        self._ai_history = {}
        self._ai_history_touch = {}
        self._ai_last_error_log = {}
        self._ai_dialog_locks = {}
        self._ai_contact_cache = {}
        self.ai_router = AICostRouter(app, BASE_DIR / "ai-usage.json")
        self._global_gate_condition = asyncio.Condition()
        self._global_active_operations = 0
        self._proxy_gate_condition = asyncio.Condition()
        self._proxy_session_assignments = {}
        # Identity probes hit the network (up to ~12s). Serialise only accounts
        # that share one proxy route; a single global lock queued every account
        # in the pool behind the slowest probe.
        self._proxy_identity_locks = {}
        self._proxy_identity_commit_lock = asyncio.Lock()

    def _proxy_identity_lock_for(self, proxy_id):
        proxy_id = str(proxy_id or "")
        lock = self._proxy_identity_locks.get(proxy_id)
        if lock is None:
            lock = asyncio.Lock()
            self._proxy_identity_locks[proxy_id] = lock
        return lock

    @asynccontextmanager
    async def global_operation_slot(self, cancel_check=None):
        """Apply one shared limit to every active account operation."""
        try:
            configured_limit = int(self.app.config_data.get("ap_batch_size", 10) or 10)
        except (TypeError, ValueError):
            configured_limit = 10
        configured_limit = max(1, configured_limit)
        async with self._global_gate_condition:
            while self._global_active_operations >= configured_limit:
                if callable(cancel_check) and cancel_check():
                    raise asyncio.CancelledError()
                if getattr(self.app, "_closing", False):
                    raise asyncio.CancelledError()
                try:
                    await asyncio.wait_for(
                        self._global_gate_condition.wait(), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    continue
            if callable(cancel_check) and cancel_check():
                raise asyncio.CancelledError()
            self._global_active_operations += 1
        try:
            yield
        finally:
            async with self._global_gate_condition:
                self._global_active_operations = max(0, self._global_active_operations - 1)
                self._global_gate_condition.notify_all()

    def proxy_by_id(self, proxy_id):
        proxy_id = str(proxy_id or "")
        return next(
            (
                proxy for proxy in self.app.config_data.get("proxies", [])
                if str(proxy.get("id", "")) == proxy_id
            ),
            None
        )

    def proxy_route_for_account(self, acc, proxy=None, *, create=True):
        proxy = proxy or self.proxy_by_id(acc.get("proxy_id"))
        if proxy is None:
            return ""
        if proxy_route_mode(proxy) == "sticky_gateway":
            token = str(acc.get("proxy_route_session", "") or "")
            if not token and create:
                used = {
                    str(item.get("proxy_route_session", "") or "")
                    for item in self.app.config_data.get("accounts", [])
                    if str(item.get("proxy_id", "")) == str(proxy.get("id", ""))
                    and str(item.get("id", "")) != str(acc.get("id", ""))
                }
                token = new_proxy_session_token()
                while token in used:
                    token = new_proxy_session_token()
                acc["proxy_route_session"] = token
            return render_proxy_route(proxy, token) or ""
        return render_proxy_route(proxy) or ""

    @staticmethod
    def _clear_account_proxy_identity(acc):
        acc["proxy_route_status"] = "unverified"
        acc["proxy_route_error"] = ""
        acc["proxy_route_error_type"] = ""
        acc["proxy_route_signature"] = ""
        acc["proxy_exit_ip"] = ""
        acc["proxy_exit_country"] = ""
        acc["proxy_exit_country_code"] = ""
        acc["proxy_exit_region"] = ""
        acc["proxy_exit_verified_at"] = ""
        acc["proxy_exit_verified_epoch"] = 0

    def clear_account_proxy(self, acc):
        acc["proxy"] = ""
        acc["proxy_id"] = ""
        acc["proxy_route_session"] = ""
        acc["proxy_route_generation"] = 0
        self._clear_account_proxy_identity(acc)
        acc["proxy_assignment_done"] = True
        acc["proxy_required"] = False
        acc["connection_mode"] = "direct"

    def bind_account_proxy(
        self, acc, proxy_id, *, required=True, force_new_session=False,
        discovery=False
    ):
        proxy = self.proxy_by_id(proxy_id)
        if proxy is None:
            raise ValueError("Выбранный прокси удалён из пула")
        if not bool(proxy.get("enabled", True)):
            raise ValueError("Выбранный прокси выключен")
        mode = proxy_route_mode(proxy)
        proxy_id = str(proxy.get("id", "") or "")
        previous_proxy_id = str(acc.get("proxy_id", "") or "")
        temporary_discovery = bool(discovery or acc.get("proxy_discovery_pending", False))
        if mode == "exclusive" and not temporary_discovery:
            assigned = [
                item for item in self.app.config_data.get("accounts", [])
                if str(item.get("proxy_id", "")) == proxy_id
                and not item.get("proxy_discovery_pending", False)
            ]
            assigned_others = [
                item for item in assigned
                if str(item.get("id", "")) != str(acc.get("id", ""))
            ]
            if previous_proxy_id != proxy_id and assigned_others:
                raise RuntimeError(
                    "Обычный прокси уже закреплён за другим аккаунтом. "
                    "Добавьте отдельный прокси или настройте Sticky-шлюз."
                )
            if all(str(item.get("id", "")) != str(acc.get("id", "")) for item in assigned):
                assigned.append(acc)
            owner = min(
                assigned,
                key=lambda item: (
                    str(item.get("added_at", "") or item.get("created_at", "")),
                    str(item.get("id", "")),
                ),
                default=acc,
            )
            if str(owner.get("id", "")) != str(acc.get("id", "")):
                raise RuntimeError(
                    "Обычный прокси уже закреплён за другим аккаунтом. "
                    "Добавьте отдельный прокси или настройте Sticky-шлюз."
                )

        if mode == "sticky_gateway":
            if "{session}" not in str(proxy.get("sticky_route_template", "") or ""):
                raise ValueError("Для Sticky-шлюза в шаблоне прокси должен быть маркер {session}")
            if force_new_session or previous_proxy_id != proxy_id or not acc.get("proxy_route_session"):
                used = {
                    str(item.get("proxy_route_session", "") or "")
                    for item in self.app.config_data.get("accounts", [])
                    if str(item.get("proxy_id", "")) == proxy_id
                    and str(item.get("id", "")) != str(acc.get("id", ""))
                }
                token = new_proxy_session_token()
                while token in used:
                    token = new_proxy_session_token()
                acc["proxy_route_session"] = token
                acc["proxy_route_generation"] = self._positive_int(
                    acc.get("proxy_route_generation", 0), 0, 0
                ) + 1
                if force_new_session:
                    acc["proxy_route_rotated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        else:
            acc["proxy_route_session"] = ""

        route = self.proxy_route_for_account(acc, proxy)
        if not route or parse_proxy_universal(route) is None:
            raise ValueError("Маршрут аккаунта сформирован некорректно")
        signature = proxy_route_signature(route)
        if signature != str(acc.get("proxy_route_signature", "") or ""):
            self._clear_account_proxy_identity(acc)
        acc["proxy"] = route
        acc["proxy_id"] = proxy_id
        acc["proxy_assignment_done"] = True
        acc["proxy_required"] = bool(required)
        acc["connection_mode"] = "proxy"
        return route, proxy_id

    def _exit_ip_conflict(self, acc, ip_address):
        if not self.app.config_data.get("proxy_unique_ip_required", True):
            return None
        current_id = str(acc.get("id", "") or "")
        current_session = str(acc.get("session", "") or "")
        for other in self.app.config_data.get("accounts", []):
            if other is acc:
                continue
            if current_id and str(other.get("id", "") or "") == current_id:
                continue
            if current_session and str(other.get("session", "") or "") == current_session:
                continue
            if (
                str(other.get("proxy_exit_ip", "") or "") == str(ip_address or "")
                and str(other.get("proxy_route_status", "")) == "verified"
            ):
                return other
        return None

    def proxy_exit_stats(self, proxy_id):
        accounts = [
            item for item in self.app.config_data.get("accounts", [])
            if str(item.get("proxy_id", "")) == str(proxy_id or "")
            and not item.get("proxy_discovery_pending", False)
        ]
        ips = [str(item.get("proxy_exit_ip", "") or "") for item in accounts if item.get("proxy_exit_ip")]
        return {
            "accounts": len(accounts),
            "verified": sum(1 for item in accounts if item.get("proxy_route_status") == "verified"),
            "unique": len(set(ips)),
            "conflicts": max(0, len(ips) - len(set(ips))),
            "blocked": sum(1 for item in accounts if item.get("proxy_route_status") == "blocked"),
        }

    async def ensure_account_proxy_identity(
        self, acc, *, force=False, rotate_conflicts=True, persist=True
    ):
        proxy_id = str(acc.get("proxy_id", "") or "")
        if not proxy_id:
            if acc.get("proxy_required"):
                raise RuntimeError("Прямое подключение запрещено, но прокси не назначен")
            return None
        proxy = self.proxy_by_id(proxy_id)
        if proxy is None or not proxy.get("enabled", True):
            raise RuntimeError("Закреплённый прокси отсутствует или выключен")

        ttl_minutes = self._positive_int(
            self.app.config_data.get("proxy_route_identity_ttl_minutes", 30), 30, 0
        )
        now_epoch = time.time()
        route = self.proxy_route_for_account(acc, proxy)
        signature = proxy_route_signature(route)
        verified_epoch = float(acc.get("proxy_exit_verified_epoch", 0) or 0)
        if (
            not force
            and acc.get("proxy_route_status") == "verified"
            and acc.get("proxy_exit_ip")
            and str(acc.get("proxy_route_signature", "")) == signature
            and ttl_minutes > 0
            and now_epoch - verified_epoch < ttl_minutes * 60
        ):
            return {
                "ip": acc.get("proxy_exit_ip", ""),
                "country": acc.get("proxy_exit_country", ""),
                "country_code": acc.get("proxy_exit_country_code", ""),
                "region": acc.get("proxy_exit_region", ""),
            }

        async with self._proxy_identity_lock_for(proxy_id):
            attempts = 1
            if proxy_route_mode(proxy) == "sticky_gateway" and rotate_conflicts:
                attempts = self._positive_int(
                    self.app.config_data.get("proxy_unique_ip_attempts", 5), 5, 1
                )
            last_error = "Не удалось проверить маршрут аккаунта"
            provider_unavailable = False
            timeout = self._positive_int(
                self.app.config_data.get("proxy_identity_timeout_seconds", 12), 12, 1
            )
            for attempt in range(attempts):
                if attempt:
                    self.bind_account_proxy(
                        acc, proxy_id, required=True, force_new_session=True,
                        discovery=bool(acc.get("proxy_discovery_pending", False))
                    )
                route = self.proxy_route_for_account(acc, proxy)
                try:
                    identity = await asyncio.to_thread(probe_proxy_identity, route, timeout)
                except GeoIdentityUnavailableError as exc:
                    last_error = f"Проверка GEO временно недоступна: {exc}"
                    provider_unavailable = True
                    break
                except Exception as exc:
                    last_error = f"Проверка IP не выполнена: {exc}"
                    continue
                if not country_matches_expected_geo(
                    proxy.get("country"), identity.get("country"), identity.get("country_code")
                ):
                    last_error = (
                        f"Выходной IP имеет GEO {identity.get('country') or identity.get('country_code')}, "
                        f"ожидалось {proxy.get('country')}"
                    )
                    continue
                # Exit-IP uniqueness is a global invariant, so only this short
                # check-and-commit section is serialised across proxies.
                async with self._proxy_identity_commit_lock:
                    conflict = self._exit_ip_conflict(acc, identity.get("ip"))
                    if conflict is not None:
                        last_error = (
                            f"IP {identity.get('ip')} уже закреплён за аккаунтом "
                            f"{conflict.get('phone') or conflict.get('session')}"
                        )
                        continue

                    checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
                    acc.update({
                        "proxy": route,
                        "proxy_route_status": "verified",
                        "proxy_route_error": "",
                        "proxy_route_error_type": "",
                        "proxy_route_signature": proxy_route_signature(route),
                        "proxy_exit_ip": identity.get("ip", ""),
                        "proxy_exit_country": identity.get("country", ""),
                        "proxy_exit_country_code": identity.get("country_code", ""),
                        "proxy_exit_region": identity.get("region", ""),
                        "proxy_exit_verified_at": checked_at,
                        "proxy_exit_verified_epoch": time.time(),
                        "connection_mode": "proxy",
                        "last_proxy_error": "",
                    })
                    if acc.get("outbound_pause_reason") == "ProxyRoute":
                        acc["outbound_paused"] = False
                        acc["outbound_pause_reason"] = ""
                    proxy["status"] = "Подключён"
                    proxy["last_error"] = ""
                    proxy["last_ip"] = identity.get("ip", "")
                    proxy["last_country"] = identity.get("country", "")
                    proxy["observed_country_code"] = identity.get("country_code", "")
                    proxy["geo_verified"] = True
                    proxy["geo_mismatch"] = False
                    proxy["assignment_eligible"] = bool(proxy.get("enabled", True))
                    if persist and hasattr(self.app, "audit_event"):
                        self.app.audit_event("account_proxy_route_verified", acc, {
                            "proxy_id": proxy_id,
                            "ip": identity.get("ip", ""),
                            "country_code": identity.get("country_code", ""),
                        })
                    if persist:
                        self.app.save_account_entry(acc)
                return identity

            acc["proxy_route_status"] = (
                "verification_unavailable" if provider_unavailable else "blocked"
            )
            acc["proxy_route_error"] = str(last_error)[:500]
            acc["proxy_route_error_type"] = (
                "geo_service" if provider_unavailable else "proxy_route"
            )
            acc["last_proxy_error"] = str(last_error)[:500]
            acc["proxy_required"] = True
            acc["connection_mode"] = "blocked"
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "ProxyRoute"
            if persist:
                self.app.save_account_entry(acc)
            raise RuntimeError(last_error)

    def discovery_proxy_route(self, proxy_id=None, acc=None):
        """Return the explicitly selected route for Session phone discovery."""
        if proxy_id is None:
            proxy_id = self.app.config_data.get("proxy_discovery_proxy_id", "")
        proxy_id = str(proxy_id or "")
        if not proxy_id:
            return "", ""
        proxy = self.proxy_by_id(proxy_id)
        if proxy is None:
            raise ValueError("Выбранный прокси первичной проверки удалён из списка")
        if not bool(proxy.get("enabled", True)):
            raise ValueError("Выбранный прокси первичной проверки выключен")
        if acc is None:
            proxy_str = render_proxy_route(proxy, "settingscheck") or ""
        else:
            proxy_str, proxy_id = self.bind_account_proxy(
                acc, proxy_id, required=True, discovery=True
            )
        if parse_proxy_universal(proxy_str) is None:
            raise ValueError("Выбранный прокси первичной проверки заполнен некорректно")
        if (
            not proxy.get("geo_verified", False)
            or proxy.get("geo_mismatch", False)
            or proxy.get("assignment_eligible", True) is False
        ):
            raise ValueError(
                "Выбранный прокси первичной проверки не прошёл проверку фактического IP и GEO"
            )
        return proxy_str, proxy_id

    @staticmethod
    def _positive_int(value, default=1, minimum=1):
        try:
            return max(minimum, int(value))
        except (TypeError, ValueError):
            return max(minimum, int(default))

    def active_proxy_sessions(self, proxy_id):
        proxy_id = str(proxy_id or "")
        assignments = list(self._proxy_session_assignments.items())
        return sorted(
            session_name
            for session_name, assigned_id in assignments
            if assigned_id == proxy_id
        )

    def connected_proxy_sessions(self, proxy_id):
        proxy_id = str(proxy_id or "")
        result = set(self.active_proxy_sessions(proxy_id))
        account_proxy_ids = {
            str(account.get("session", "")): str(account.get("proxy_id", "") or "")
            for account in self.app.config_data.get("accounts", [])
        }
        for session_name, client in list(self._clients.items()):
            if (
                account_proxy_ids.get(str(session_name)) == proxy_id
                and client is not None
                and client.is_connected()
            ):
                result.add(str(session_name))
        return sorted(result)

    def proxy_capacity_snapshot(self, proxy_id):
        proxy = self.proxy_by_id(proxy_id)
        limit = self._positive_int(
            proxy.get("max_parallel", 1) if proxy else 1,
            default=1,
            minimum=1
        )
        sessions = self.active_proxy_sessions(proxy_id)
        return {
            "active": len(sessions),
            "limit": limit,
            "sessions": sessions,
        }

    async def _acquire_proxy_connection(self, acc, session_name, cancel_check=None):
        proxy_id = str(acc.get("proxy_id", "") or "")
        if not proxy_id:
            if acc.get("proxy_required"):
                raise RuntimeError(
                    "Для аккаунта запрещено прямое подключение, но прокси не назначен"
                )
            return ""

        proxy = self.proxy_by_id(proxy_id)
        if proxy is None:
            raise RuntimeError("Закреплённый прокси удалён из пула")
        if not bool(proxy.get("enabled", True)):
            raise RuntimeError("Закреплённый прокси выключен")
        if parse_proxy_universal(self.proxy_route_for_account(acc, proxy)) is None:
            raise RuntimeError("Персональный маршрут аккаунта заполнен некорректно")

        limit = self._positive_int(proxy.get("max_parallel", 1), 1, 1)
        async with self._proxy_gate_condition:
            while True:
                if callable(cancel_check) and cancel_check():
                    raise asyncio.CancelledError()
                if getattr(self.app, "_closing", False):
                    raise asyncio.CancelledError()
                current = self._proxy_session_assignments.get(session_name)
                if current == proxy_id:
                    return proxy_id
                active = sum(
                    1 for assigned_id in self._proxy_session_assignments.values()
                    if assigned_id == proxy_id
                )
                if active < limit:
                    self._proxy_session_assignments[session_name] = proxy_id
                    return proxy_id
                try:
                    await asyncio.wait_for(
                        self._proxy_gate_condition.wait(), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    continue

    async def _release_proxy_connection(self, session_name):
        async with self._proxy_gate_condition:
            proxy_id = self._proxy_session_assignments.pop(session_name, "")
            self._proxy_gate_condition.notify_all()
        return proxy_id

    def _mark_proxy_result(self, proxy_id, *, ok, error="", latency_ms=0):
        proxy = self.proxy_by_id(proxy_id)
        if proxy is None:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        proxy["status"] = "Подключён" if ok else "Ошибка"
        proxy["last_check_at"] = now
        proxy["last_error"] = "" if ok else str(error)[:500]
        if latency_ms:
            proxy["last_latency_ms"] = max(0, int(latency_ms))
        if hasattr(self.app, "proxy_event"):
            self.app.proxy_event(
                proxy,
                "connect_ok" if ok else "connect_error",
                {"error": str(error)[:300]} if error else {}
            )
        else:
            if hasattr(self.app, "persist_config"):
                self.app.persist_config()
            else:
                save_json(CONFIG_FILE, self.app.config_data)

    async def observe_proxy_authorization(self, client, acc):
        """Зафиксировать фактический IP именно этой Telegram Session."""
        proxy_id = str(acc.get("proxy_id", "") or "")
        if not proxy_id:
            return None
        response = await client(functions.account.GetAuthorizationsRequest())
        current = next(
            (
                item for item in list(getattr(response, "authorizations", []) or [])
                if bool(getattr(item, "current", False))
            ),
            None
        )
        if current is None:
            return None
        proxy = self.proxy_by_id(proxy_id)
        if proxy is None:
            return None
        observed_ip = str(getattr(current, "ip", "") or "")
        observed_country = str(getattr(current, "country", "") or "")
        observed_region = str(getattr(current, "region", "") or "")
        matches_geo = country_matches_expected_geo(
            proxy.get("country"), observed_country, ""
        )
        conflict = self._exit_ip_conflict(acc, observed_ip) if observed_ip else None
        checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
        acc["proxy_exit_ip"] = observed_ip
        acc["proxy_exit_country"] = observed_country
        acc["proxy_exit_region"] = observed_region
        acc["proxy_exit_verified_at"] = checked_at
        acc["proxy_exit_verified_epoch"] = time.time()
        acc["proxy_route_signature"] = proxy_route_signature(acc.get("proxy", ""))
        acc["last_proxy_connected_at"] = checked_at
        acc["last_proxy_error"] = ""
        acc["last_proxy_observation_error"] = ""
        blocked_reason = ""
        if not matches_geo:
            blocked_reason = (
                f"Telegram видит GEO {observed_country or 'неизвестно'}, "
                f"ожидалось {proxy.get('country')}"
            )
        elif conflict is not None:
            blocked_reason = (
                f"Telegram видит IP {observed_ip}, который уже закреплён за "
                f"{conflict.get('phone') or conflict.get('session')}"
            )
        if blocked_reason:
            acc["proxy_route_status"] = "blocked"
            acc["proxy_route_error"] = blocked_reason
            acc["last_proxy_error"] = blocked_reason
            acc["connection_mode"] = "blocked"
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "ProxyRoute"
        else:
            acc["proxy_route_status"] = "verified"
            acc["proxy_route_error"] = ""
            acc["connection_mode"] = "proxy"
        proxy["last_ip"] = observed_ip
        proxy["last_country"] = observed_country
        proxy["last_region"] = observed_region
        proxy["last_check_at"] = checked_at
        proxy["geo_verified"] = bool(observed_country) and matches_geo
        proxy["geo_mismatch"] = bool(observed_country) and not matches_geo
        proxy["assignment_eligible"] = bool(proxy.get("enabled", True)) and matches_geo
        proxy["status"] = "Подключён" if matches_geo else "GEO не совпало"
        proxy["last_error"] = blocked_reason if blocked_reason else ""
        if hasattr(self.app, "proxy_event"):
            self.app.proxy_event(
                proxy,
                "authorization_observed",
                {
                    "account": str(acc.get("phone", "")),
                    "ip": observed_ip,
                    "country": observed_country,
                    "geo_match": matches_geo,
                    "conflict": bool(conflict),
                }
            )
        self.app.save_account_entry(acc)
        if blocked_reason:
            raise RuntimeError(blocked_reason)
        return {"ip": observed_ip, "country": observed_country, "region": observed_region}

    def ai_dialog_lock(self, session_name, sender_id):
        key = (str(session_name), int(sender_id))
        lock = self._ai_dialog_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._ai_dialog_locks[key] = lock
        return lock

    def session_lock(self, session_name):
        """Return the single asyncio lock used for one Telethon session."""
        lock = self._session_locks.get(session_name)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_name] = lock
        return lock

    def _select_api_profile(self, fp):
        """Return the one API template matching the selected client family."""
        client_type = normalize_client_type(
            (fp or {}).get("client_type")
            or (fp or {}).get("platform")
            or self.app.config_data.get("default_client_type", "telegram_android")
        )
        selected_api = api_profile_for_client(
            client_type, api_pools=self.app.config_data.get("api_pools", [])
        )
        return {
            "client_type": client_type,
            "platform": selected_api.get("platform", "android"),
            "api_id": int(str(selected_api.get("api_id", 0)).strip()),
            "api_hash": str(selected_api.get("api_hash", "")).strip(),
            "name": selected_api.get("name", "Assigned API"),
            "lang_pack": selected_api.get("lang_pack", ""),
        }

    @staticmethod
    def _account_has_authorization_evidence(acc):
        return bool(
            acc.get("profile_identity_verified")
            or acc.get("last_health_check_at")
            or str(acc.get("status", "")).startswith("🟢")
        )

    def _ensure_client_profile(self, acc):
        """Create one coherent client identity and never randomize it on login."""
        watched_keys = (
            "client_profile", "client_profile_status", "client_profile_error",
            "client_profile_signature", "client_profile_locked", "fingerprint",
            "api_profile", "device_info",
        )
        before = json.dumps(
            {key: acc.get(key) for key in watched_keys},
            ensure_ascii=False, sort_keys=True, default=str,
        )
        profile = acc.get("client_profile")
        has_evidence = self._account_has_authorization_evidence(acc)

        if not isinstance(profile, dict) or not profile.get("device_model"):
            legacy_fp = acc.get("fingerprint")
            legacy_api = acc.get("api_profile")
            if isinstance(legacy_fp, dict) and legacy_fp.get("device_model"):
                profile = client_profile_from_legacy(
                    legacy_fp, legacy_api, country_name=acc.get("country", ""),
                    source="legacy_locked" if has_evidence else "legacy_migration",
                )
                legacy_errors, legacy_warnings = assess_client_profile(profile)
                if not has_evidence and (legacy_errors or legacy_warnings):
                    profile = None
            else:
                profile = None

        if not isinstance(profile, dict):
            profile = generate_client_profile(
                country_name=acc.get("country", ""),
                client_type=self.app.config_data.get(
                    "default_client_type", "telegram_android"
                ),
                api_pools=self.app.config_data.get("api_pools", []),
                source="generated_missing_json" if acc.get("session") else "generated",
            )

        profile["client_type"] = normalize_client_type(
            profile.get("client_type") or profile.get("platform")
        )
        profile.setdefault("locked", True)
        profile.setdefault("assigned_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
        profile.setdefault("source", "generated")
        profile.setdefault("signature", client_profile_signature(profile))
        errors, warnings = assess_client_profile(profile)

        # Неавторизованную старую Session можно безопасно подготовить заново.
        # У уже рабочей Session параметры не подменяются молча.
        if errors and not has_evidence:
            profile = generate_client_profile(
                country_name=acc.get("country", ""),
                client_type=self.app.config_data.get(
                    "default_client_type", "telegram_android"
                ),
                api_pools=self.app.config_data.get("api_pools", []),
                source="repaired_before_first_connection",
            )
            errors, warnings = assess_client_profile(profile)

        signature_changed = any(
            "изменились после закрепления" in warning for warning in warnings
        )
        if errors or signature_changed:
            status = "needs_review"
        elif warnings:
            status = "legacy_review" if has_evidence else "review"
        else:
            status = "locked"

        acc["client_profile"] = profile
        acc["client_profile_status"] = status
        acc["client_profile_error"] = "; ".join(errors + warnings)
        acc["client_profile_signature"] = str(profile.get("signature", ""))
        acc["client_profile_locked"] = True
        acc["fingerprint"] = fingerprint_from_client_profile(profile)
        acc["api_profile"] = api_from_client_profile(profile)
        acc["device_info"] = f"{profile.get('device_model')} ({profile.get('system_version')})"

        after = json.dumps(
            {key: acc.get(key) for key in watched_keys},
            ensure_ascii=False, sort_keys=True, default=str,
        )
        return profile, before != after

    def _ensure_account_runtime(self, acc):
        """Create missing runtime data once and keep it fixed for the account."""
        changed = False

        if not acc.get("telegram_user_id") and not str(acc.get("phone", "") or "").strip():
            if not acc.get("proxy_discovery_pending", False):
                acc["proxy_discovery_pending"] = True
                changed = True
        elif acc.get("proxy_discovery_pending"):
            # A phone obtained from sidecar/Telegram makes the discovery route
            # temporary immediately. Release it before normal GEO assignment so
            # it never consumes or bypasses the permanent 1:1 proxy policy.
            self.clear_account_proxy(acc)
            acc.pop("discovery_proxy_id_used", None)
            acc["proxy_discovery_pending"] = False
            acc["proxy_assignment_done"] = False
            changed = True

        client_profile, profile_changed = self._ensure_client_profile(acc)
        changed = changed or profile_changed
        fp = fingerprint_from_client_profile(client_profile)
        api_profile = api_from_client_profile(client_profile)

        proxy_str = str(acc.get("proxy", "") or "")
        proxy_id = str(acc.get("proxy_id", "") or "")
        if acc.get("proxy_discovery_pending", False):
            configured_discovery_id = str(
                self.app.config_data.get("proxy_discovery_proxy_id", "") or ""
            )
            previous_discovery_id = str(acc.get("discovery_proxy_id_used", "") or "")
            if configured_discovery_id:
                proxy_str, proxy_id = self.discovery_proxy_route(acc=acc)
                if (
                    str(acc.get("proxy", "") or "") != proxy_str
                    or str(acc.get("proxy_id", "") or "") != proxy_id
                    or previous_discovery_id != proxy_id
                ):
                    acc["proxy"] = proxy_str
                    acc["proxy_id"] = proxy_id
                    acc["discovery_proxy_id_used"] = proxy_id
                    acc["proxy_assignment_done"] = True
                    acc["proxy_required"] = True
                    acc["connection_mode"] = "proxy"
                    changed = True
            elif previous_discovery_id:
                proxy_str, proxy_id = "", ""
                self.clear_account_proxy(acc)
                acc.pop("discovery_proxy_id_used", None)
                acc["proxy_assignment_done"] = False
                acc["proxy_required"] = bool(
                    self.app.config_data.get("proxy_require_for_new_accounts", False)
                )
                acc["connection_mode"] = "blocked" if acc["proxy_required"] else "direct"
                changed = True
        if proxy_str and not proxy_id:
            proxy_id = next(
                (
                    str(proxy.get("id", ""))
                    for proxy in self.app.config_data.get("proxies", [])
                    if format_proxy_string(proxy) == proxy_str
                ),
                ""
            )
            if proxy_id:
                acc["proxy_id"] = proxy_id
                changed = True
        assigned_proxy = self.proxy_by_id(proxy_id) if proxy_id else None

        if proxy_id:
            if assigned_proxy is None:
                raise ValueError("Закреплённый прокси больше не существует в пуле")
            if not bool(assigned_proxy.get("enabled", True)):
                raise ValueError("Закреплённый прокси выключен")
            current_proxy_str, proxy_id = self.bind_account_proxy(
                acc,
                proxy_id,
                required=bool(acc.get("proxy_required", True)),
                discovery=bool(acc.get("proxy_discovery_pending", False)),
            )
            if parse_proxy_universal(current_proxy_str) is None:
                raise ValueError("Закреплённый прокси имеет некорректные параметры")
            if proxy_str != current_proxy_str:
                proxy_str = current_proxy_str
                acc["proxy"] = proxy_str
                changed = True

        if not acc.get("proxy_assignment_done", False):
            if (
                not proxy_str
                and self.app.config_data.get("proxy_auto_assign_by_geo", True)
            ):
                proxy_str, _, proxy_id = self._get_proxy_by_geo(
                    acc.get("country"), account=acc
                )
            acc["proxy"] = proxy_str or ""
            acc["proxy_id"] = proxy_id or ""
            acc["proxy_assignment_done"] = True
            acc["proxy_required"] = bool(proxy_str) or bool(
                self.app.config_data.get("proxy_require_for_new_accounts", False)
            )
            acc["connection_mode"] = (
                "proxy" if proxy_str else
                "blocked" if acc["proxy_required"] else "direct"
            )
            changed = True

        if acc.get("proxy_required") and not acc.get("proxy"):
            raise ValueError(
                "Для аккаунта запрещено прямое подключение, но подходящий прокси не найден"
            )

        if changed:
            self.app.save_account_entry(acc)

        return fp, api_profile, acc.get("proxy", "")

    def _get_proxy_by_geo(self, country_name, exclude_ids=None, account=None):
        proxies = self.app.config_data.get("proxies", [])
        accounts = self.app.config_data.get("accounts", [])
        valid_proxies = []
        excluded = {str(item) for item in (exclude_ids or set()) if str(item)}
        compatible_countries = {str(country_name or "")}
        if country_name in {"🇰🇿 Казахстан", "🇷🇺 Россия"}:
            # Старые базы могли хранить общий пул +7 как «СНГ».
            compatible_countries.add("🇰🇿/🇷🇺 СНГ")
        for proxy in proxies:
            if str(proxy.get("id", "")) in excluded:
                continue
            if proxy.get("country") not in compatible_countries or not bool(proxy.get("enabled", True)):
                continue
            if self.app.config_data.get("proxy_require_verified_geo_for_assignment", True):
                if not proxy.get("geo_verified") or proxy.get("geo_mismatch"):
                    continue
            if proxy.get("assignment_eligible", True) is False:
                continue
            assigned = sum(
                1 for assigned_account in accounts
                if str(assigned_account.get("proxy_id", "")) == str(proxy.get("id", ""))
                and not assigned_account.get("proxy_discovery_pending", False)
                and (
                    not isinstance(account, dict)
                    or str(assigned_account.get("id", "")) != str(account.get("id", ""))
                )
            )
            max_accounts = self._positive_int(proxy.get("max_accounts", 1), 1, 1)
            if assigned < max_accounts:
                valid_proxies.append((assigned / max_accounts, assigned, proxy))
        
        if valid_proxies:
            _, _, p = min(valid_proxies, key=lambda item: (item[0], item[1], str(item[2].get("id", ""))))
            self.app.log(f"🌍 Найден прокси для ГЕО {country_name}: {p['host']}:{p['port']}")
            if account is not None:
                route, proxy_id = self.bind_account_proxy(account, p.get("id"), required=True)
                rotation_url = render_proxy_rotation_url(
                    p, account.get("proxy_route_session", "")
                )
                return route, rotation_url, proxy_id
            route = render_proxy_route(
                p, "selectioncheck" if proxy_route_mode(p) == "sticky_gateway" else ""
            )
            return route, p.get("rotation_url"), p.get("id")
        
        return None, None, None

    def create_client(self, session_name, proxy_str=None, fp_params=None, api_profile=None):
        session_path = session_base_path(session_name)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        
        fp = fp_params or generate_random_fingerprint(
            client_type=self.app.config_data.get("default_client_type", "telegram_android")
        )
        selected_api = api_profile or self._select_api_profile(fp)

        combined_profile = {**fp, **selected_api}
        profile_errors, _profile_warnings = assess_client_profile(combined_profile)
        if profile_errors:
            raise ValueError(
                "Профиль Telegram-клиента заполнен некорректно: "
                + "; ".join(profile_errors)
            )

        val_api_id = int(str(selected_api.get("api_id", 2040)).strip())
        val_api_hash = str(selected_api.get("api_hash", "")).strip()
        if val_api_id <= 0 or not val_api_hash:
            raise ValueError("За аккаунтом закреплён некорректный API ID/API Hash")

        proxy_config = parse_proxy_universal(proxy_str)
        if proxy_str and proxy_config is None:
            raise ValueError("Закреплённый прокси имеет некорректный формат; прямое соединение запрещено")

        return TelegramClient(
            str(session_path), val_api_id, val_api_hash,
            device_model=fp.get("device_model", "Samsung SM-S911B"),
            system_version=fp.get("system_version", "SDK 33"),
            app_version=fp.get("app_version", "11.3.2 (53932)"),
            lang_code=fp.get("lang_code", "en"),
            system_lang_code=fp.get("system_lang_code", "en-US"),
            proxy=proxy_config,
            flood_sleep_threshold=0,
            request_retries=1,
            connection_retries=1,
            retry_delay=2
        )

    def create_client_for_account(self, acc):
        fp, api_profile, proxy_str = self._ensure_account_runtime(acc)
        if acc.get("client_profile_status") == "needs_review":
            raise ValueError(
                "Закреплённый профиль устройства заблокирован проверкой: "
                + str(acc.get("client_profile_error") or "проверьте API и fingerprint")
            )
        return self.create_client(
            acc["session"],
            proxy_str=proxy_str,
            fp_params=fp,
            api_profile=api_profile
        )

    @asynccontextmanager
    async def account_client(self, acc, keep_connected=False, cancel_check=None):
        """Reuse one client and serialize all operations for one .session file."""
        session_name = acc["session"]
        lock = self.session_lock(session_name)

        async with lock:
            if callable(cancel_check) and cancel_check():
                raise asyncio.CancelledError()
            if acc.get("proxy_id"):
                await self.ensure_account_proxy_identity(acc)
            client = self._clients.get(session_name)
            if client is None:
                client = self.create_client_for_account(acc)
                self._clients[session_name] = client

            proxy_id = ""
            if not client.is_connected():
                try:
                    proxy_id = await self._acquire_proxy_connection(
                        acc, session_name, cancel_check=cancel_check
                    )
                    started = time.monotonic()
                    await client.connect()
                    if proxy_id:
                        self._mark_proxy_result(
                            proxy_id,
                            ok=True,
                            latency_ms=max(1, int((time.monotonic() - started) * 1000))
                        )
                        acc["last_proxy_connected_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        acc["last_proxy_error"] = ""
                except asyncio.CancelledError:
                    await self._release_proxy_connection(session_name)
                    self._clients.pop(session_name, None)
                    raise
                except Exception as exc:
                    failed_proxy_id = proxy_id or str(acc.get("proxy_id", "") or "")
                    if failed_proxy_id:
                        self._mark_proxy_result(failed_proxy_id, ok=False, error=exc)
                        acc["last_proxy_error"] = str(exc)[:500]
                    await self._release_proxy_connection(session_name)
                    self._clients.pop(session_name, None)
                    raise
            elif acc.get("proxy_id") and session_name not in self._proxy_session_assignments:
                try:
                    await self._acquire_proxy_connection(
                        acc, session_name, cancel_check=cancel_check
                    )
                except asyncio.CancelledError:
                    if client.is_connected():
                        await client.disconnect()
                    self._clients.pop(session_name, None)
                    await self._release_proxy_connection(session_name)
                    raise

            if keep_connected:
                self._persistent_sessions.add(session_name)

            terminal_error = False
            try:
                yield client
            except SESSION_TERMINAL_ERRORS:
                terminal_error = True
                raise
            finally:
                if terminal_error:
                    self._persistent_sessions.discard(session_name)
                    if client.is_connected():
                        await client.disconnect()
                    self._clients.pop(session_name, None)
                    await self._release_proxy_connection(session_name)
                elif session_name not in self._persistent_sessions:
                    await client.disconnect()
                    self._clients.pop(session_name, None)
                    await self._release_proxy_connection(session_name)

    async def release_account_client(self, session_name):
        lock = self.session_lock(session_name)
        async with lock:
            client = self._clients.pop(session_name, None)
            self._persistent_sessions.discard(session_name)
            if client and client.is_connected():
                await client.disconnect()
            await self._release_proxy_connection(session_name)

    async def release_all_clients(self):
        for session_name in list(self._clients):
            try:
                await self.release_account_client(session_name)
            except Exception as exc:
                self.app.log(f"⚠️ Ошибка завершения session {session_name}: {exc}")

    @staticmethod
    def status_from_error(exc):
        if isinstance(exc, SessionRevokedError):
            return "🔴 Сессия отозвана"
        if isinstance(exc, AuthKeyUnregisteredError):
            return "🔴 Требуется вход"
        if isinstance(exc, SessionExpiredError):
            return "🔴 Сессия истекла"
        if isinstance(exc, UserDeactivatedBanError):
            return "🔴 Аккаунт деактивирован"
        if isinstance(exc, UserDeactivatedError):
            return "🔴 Аккаунт удалён"
        if isinstance(exc, FloodWaitError):
            seconds = getattr(exc, "seconds", 0)
            return f"🟡 FloodWait {seconds} сек."
        if isinstance(exc, PeerFloodError):
            return "🟡 Ограничение сообщений"
        if isinstance(exc, ApiIdInvalidError):
            return "🟠 Ошибка API"
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            return "🟠 Ошибка сети"
        return "🟠 Техническая ошибка"

    def save_error_status(self, acc, exc):
        acc["status"] = self.status_from_error(exc)
        acc["last_error"] = str(exc)
        acc["last_error_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        acc["last_error_category"] = "technical"
        if acc.get("proxy_id") and isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            acc["last_proxy_error"] = str(exc)[:500]
            self._mark_proxy_result(acc.get("proxy_id"), ok=False, error=exc)

        if isinstance(exc, FloodWaitError):
            acc["last_error_category"] = "floodwait"
            acc["restriction_state"] = "flood_wait"
            seconds = max(0, int(getattr(exc, "seconds", 0) or 0))
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "FloodWait"
            acc["cooldown_until"] = time.time() + seconds
            acc["manual_review_required"] = False
        elif isinstance(exc, PeerFloodError):
            acc["last_error_category"] = "peer_flood"
            acc["restriction_state"] = "message_restricted"
            acc["operator_state"] = "spam"
            acc["folder"] = "temporary_restricted"
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "PeerFlood"
            acc["manual_review_required"] = True
            acc.pop("cooldown_until", None)
        elif isinstance(exc, SESSION_TERMINAL_ERRORS):
            acc["last_error_category"] = "session"
            acc["restriction_state"] = "authorization_required"
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "SessionError"
            acc["manual_review_required"] = True
            acc.pop("cooldown_until", None)
            if isinstance(exc, (UserDeactivatedBanError, UserDeactivatedError)):
                acc["last_error_category"] = "banned"
                acc["restriction_state"] = "permanent"
                acc["operator_state"] = "banned"
                acc["folder"] = "permanent_restricted"
        elif isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            acc["last_error_category"] = "proxy" if acc.get("proxy_id") else "network"
            acc["restriction_state"] = "technical"
        acc["lifecycle_stage"] = "paused" if acc.get("outbound_paused") else "review"
        if hasattr(self.app, "audit_event"):
            self.app.audit_event(
                "account_error", acc,
                {"status": acc.get("status", ""), "error_type": type(exc).__name__}
            )
        self.app.save_account_entry(acc)

    def can_run_outbound(self, acc):
        """Return whether an account may send anything without bypassing limits."""
        return outbound_verdict(
            acc, self.app.config_data, on_unpause=self.app.save_account_entry
        )

    def _reserve_ai_reply(self, session_name, sender_id):
        now = time.monotonic()
        window_seconds = max(1, int(self.app.config_data.get("ai_reply_window_seconds", 600)))
        max_replies = max(1, int(self.app.config_data.get("ai_max_replies_per_window", 3)))
        key = (session_name, int(sender_id))
        recent = [stamp for stamp in self._ai_reply_windows.get(key, []) if now - stamp < window_seconds]
        if len(recent) >= max_replies:
            self._ai_reply_windows[key] = recent
            return False
        recent.append(now)
        self._ai_reply_windows[key] = recent
        return True

    def _release_ai_reply_reservation(self, session_name, sender_id):
        key = (session_name, int(sender_id))
        recent = list(self._ai_reply_windows.get(key, []))
        if recent:
            recent.pop()
        if recent:
            self._ai_reply_windows[key] = recent
        else:
            self._ai_reply_windows.pop(key, None)

    def _get_ai_history(self, session_name, sender_id):
        limit = max(0, int(self.app.config_data.get("ai_history_messages", 6)))
        if limit == 0:
            return []
        key = (session_name, int(sender_id))
        if key in self._ai_history:
            self._ai_history_touch[key] = time.monotonic()
        return list(self._ai_history.get(key, []))[-limit:]

    def _append_ai_history(self, session_name, sender_id, user_text, assistant_text):
        key = (session_name, int(sender_id))
        configured_limit = max(0, int(self.app.config_data.get("ai_history_messages", 6)))
        if configured_limit == 0:
            self._ai_history.pop(key, None)
            self._ai_history_touch.pop(key, None)
            return
        limit = max(2, configured_limit)
        history = self._ai_history.setdefault(key, [])
        history.extend([
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text}
        ])
        self._ai_history[key] = history[-limit:]
        self._ai_history_touch[key] = time.monotonic()

    def prune_runtime_caches(self, ttl_seconds=86400, max_dialogs=500):
        """Bound per-dialog RAM caches for long-running application sessions."""
        now = time.monotonic()
        try:
            ttl = max(0.0, float(ttl_seconds or 0))
        except (TypeError, ValueError):
            ttl = 86400.0
        try:
            max_items = max(0, int(max_dialogs or 0))
        except (TypeError, ValueError):
            max_items = 500

        removed_history = 0
        if ttl > 0:
            for key in list(self._ai_history):
                touched = float(self._ai_history_touch.get(key, 0.0) or 0.0)
                if touched and now - touched > ttl:
                    self._ai_history.pop(key, None)
                    self._ai_history_touch.pop(key, None)
                    removed_history += 1
        if max_items > 0 and len(self._ai_history) > max_items:
            ordered = sorted(
                self._ai_history,
                key=lambda key: float(self._ai_history_touch.get(key, 0.0) or 0.0),
            )
            for key in ordered[: max(0, len(ordered) - max_items)]:
                self._ai_history.pop(key, None)
                self._ai_history_touch.pop(key, None)
                removed_history += 1

        window_seconds = max(1, int(self.app.config_data.get("ai_reply_window_seconds", 600) or 600))
        for key in list(self._ai_reply_windows):
            recent = [stamp for stamp in self._ai_reply_windows.get(key, []) if now - stamp < window_seconds]
            if recent:
                self._ai_reply_windows[key] = recent
            else:
                self._ai_reply_windows.pop(key, None)

        for key, stamp in list(self._ai_last_error_log.items()):
            if now - float(stamp or 0.0) > 3600:
                self._ai_last_error_log.pop(key, None)
        for session_name, cached in list(self._ai_contact_cache.items()):
            try:
                stale = now - float(cached[0]) > 3600
            except Exception:
                stale = True
            if stale:
                self._ai_contact_cache.pop(session_name, None)

        active_history_keys = set(self._ai_history)
        for key, lock in list(self._ai_dialog_locks.items()):
            if key not in active_history_keys and not lock.locked():
                self._ai_dialog_locks.pop(key, None)
        return {
            "history_removed": removed_history,
            "history_dialogs": len(self._ai_history),
            "reply_windows": len(self._ai_reply_windows),
            "contact_cache": len(self._ai_contact_cache),
        }

    async def prune_runtime_clients(self, active_session_names):
        """Release clients/locks that belong to accounts no longer present in the active database."""
        active = {str(item) for item in (active_session_names or []) if str(item)}
        released = 0
        for session_name in list(self._clients):
            if str(session_name) not in active:
                try:
                    await self.release_account_client(session_name)
                    released += 1
                except Exception:
                    pass
        self._persistent_sessions.intersection_update(active)
        for session_name, lock in list(self._session_locks.items()):
            if str(session_name) not in active and session_name not in self._clients and not lock.locked():
                self._session_locks.pop(session_name, None)
        return {"released_clients": released, "client_objects": len(self._clients)}

    def _log_ai_error(self, session_name, error_text):
        now = time.monotonic()
        key = (session_name, error_text)
        if now - self._ai_last_error_log.get(key, 0) >= 60:
            self._ai_last_error_log[key] = now
            self.app.log(f"⚠️ [{session_name}] {error_text}")

    def invalidate_ai_contact_cache(self, session_name=None):
        if session_name is None:
            self._ai_contact_cache.clear()
        else:
            self._ai_contact_cache.pop(str(session_name), None)

    async def _ai_contact_ids(self, client, session_name, max_age_seconds=300):
        session_name = str(session_name)
        now = time.monotonic()
        cached = self._ai_contact_cache.get(session_name)
        if cached and now - float(cached[0]) <= max_age_seconds:
            return set(cached[1])
        result = await client(functions.contacts.GetContactsRequest(hash=0))
        ids = {
            int(user.id) for user in getattr(result, "users", [])
            if getattr(user, "id", None) is not None
        }
        self._ai_contact_cache[session_name] = (now, ids)
        return ids

    async def _is_ai_sender_allowed(self, client, account, sender_id, sender):
        """AI permission is derived from the Telegram contact book itself."""
        if not self.app.config_data.get("ai_contacts_only", True):
            return True
        if sender and bool(getattr(sender, "contact", False)):
            return True
        try:
            contact_ids = await self._ai_contact_ids(client, account.get("session", ""))
        except Exception as exc:
            self._log_ai_error(account.get("session", ""), f"Не удалось проверить контакты Telegram: {exc}")
            return False
        try:
            return int(sender_id) in contact_ids
        except (TypeError, ValueError):
            return False

    async def refresh_twofa_state(self, client, acc):
        """Read whether Telegram 2FA is enabled without requesting the password."""
        password_state = await client(functions.account.GetPasswordRequest())
        enabled = bool(getattr(password_state, "has_password", False))
        acc["twofa_status"] = "enabled" if enabled else "disabled"
        acc["is_2fa_set"] = enabled
        acc["twofa_checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        acc["twofa_password_known"] = bool(acc.get("twoFA")) if enabled else False
        target_password = str(self.app.config_data.get("ap_custom_2fa_pwd", "1") or "1")
        acc["twofa_managed"] = bool(
            enabled
            and acc.get("twofa_managed_verified", False)
            and acc.get("twofa_password_known")
            and str(acc.get("twoFA", "")) == target_password
        )
        if not enabled:
            acc["twofa_managed_verified"] = False
        return enabled

    @staticmethod
    def classify_spam_bot_response(text):
        """Classify @SpamBot text conservatively across common UI languages."""
        original = re.sub(r"\s+", " ", str(text or "")).strip()
        normalized = original.casefold()
        if not normalized:
            return {"status": "unknown", "summary": "SpamBot вернул пустой ответ"}

        clear_markers = (
            "no limits are currently applied", "free as a bird",
            "free from any restrictions", "никаких ограничений",
            "свободны как птица", "жодних обмежень", "вільні як птах",
            "sin ninguna restricción", "no hay límites", "sem restrições",
            "nenhuma limitação", "brak ograniczeń", "żadnych ograniczeń",
            "keine einschränkungen", "keine beschränkungen",
            "tidak ada batasan", "tidak ada pembatasan",
            "không có hạn chế", "không bị hạn chế",
        )
        permanent_markers = (
            "permanently limited", "will not be lifted", "cannot be lifted",
            "permanent restriction", "навсегда", "не будут сняты",
            "не может быть снято", "постоянное ограничение",
            "довіч", "не буде знято", "permanentemente",
            "permanente", "na stałe", "dauerhaft",
        )
        temporary_markers = (
            "limited until", "automatically released on", "automatically lifted",
            "ограничения будут сняты", "ограничение будет снято", "ограничен до",
            "обмеження буде знято", "обмежено до", "hasta el", "até ",
            "do dnia", "bis zum", "dibatasi hingga", "hạn chế đến",
        )
        limited_markers = (
            "account is limited", "your account was limited", "some limits",
            "only send messages to mutual contacts", "reported your messages",
            "аккаунт ограничен", "ваш аккаунт был ограничен", "ограничена отправка",
            "можете отправлять сообщения только", "на ваш аккаунт поступили жалобы",
            "обліковий запис обмежено", "можете надсилати повідомлення лише",
            "cuenta está limitada", "conta está limitada", "konto jest ograniczone",
            "konto wurde eingeschränkt", "akun dibatasi", "tài khoản bị hạn chế",
        )

        if any(marker in normalized for marker in clear_markers):
            status = "clear"
            summary = "Ограничений на отправку сообщений не найдено"
        elif any(marker in normalized for marker in permanent_markers):
            status = "permanent"
            summary = "SpamBot сообщает постоянное ограничение"
        elif any(marker in normalized for marker in temporary_markers):
            status = "temporary"
            summary = "SpamBot сообщает временное ограничение"
        elif any(marker in normalized for marker in limited_markers):
            status = "limited"
            summary = "SpamBot сообщает об ограничении сообщений"
        else:
            status = "unknown"
            summary = "Ответ SpamBot не удалось распознать автоматически"
        return {"status": status, "summary": summary, "response": original[:1200]}

    @staticmethod
    def telegram_restriction_reasons(user):
        result = []
        for item in getattr(user, "restriction_reason", None) or []:
            platform = str(getattr(item, "platform", "") or "").strip()
            reason = str(getattr(item, "reason", "") or "").strip()
            text = str(getattr(item, "text", "") or "").strip()
            rendered = " · ".join(part for part in (platform, reason, text) if part)
            if rendered and rendered not in result:
                result.append(rendered[:500])
        return result[:10]

    async def check_spam_bot(self, client, acc):
        """Ask Telegram's official @SpamBot and update fail-closed restriction state."""
        try:
            timeout = max(
                5, int(self.app.config_data.get("spam_check_timeout_seconds", 25) or 25)
            )
        except (TypeError, ValueError):
            timeout = 25
        previous = str(acc.get("spam_bot_status", "not_checked") or "not_checked")
        try:
            async with client.conversation("SpamBot", timeout=timeout, exclusive=True) as conv:
                await conv.send_message("/start")
                response = await conv.get_response()
            result = self.classify_spam_bot_response(
                getattr(response, "raw_text", None) or getattr(response, "message", "")
            )
        except ACCOUNT_STATUS_ERRORS:
            raise
        except Exception as exc:
            result = {
                "status": "error",
                "summary": f"SpamBot недоступен: {type(exc).__name__}",
                "response": "",
            }

        checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
        status = result["status"]
        acc["spam_bot_status"] = status
        acc["spam_bot_summary"] = result["summary"]
        acc["spam_bot_response"] = result.get("response", "")
        acc["spam_bot_checked_at"] = checked_at
        acc["spam_bot_checked_epoch"] = time.time()

        if status == "clear":
            acc["spam_bot_clear_streak"] = int(acc.get("spam_bot_clear_streak", 0) or 0) + 1
            if acc.get("outbound_pause_reason") == "SpamBotUnknown":
                acc["restriction_state"] = "none"
                acc["outbound_paused"] = False
                acc["manual_review_required"] = False
                acc["status"] = "🟢 Валид"
                acc.pop("outbound_pause_reason", None)
                acc.pop("cooldown_until", None)
            if (
                acc["spam_bot_clear_streak"] >= 2
                and acc.get("outbound_pause_reason") in {"PeerFlood", "SpamBot"}
            ):
                acc["restriction_state"] = "none"
                acc["outbound_paused"] = False
                acc["manual_review_required"] = False
                acc["status"] = "🟢 Валид"
                acc.pop("outbound_pause_reason", None)
                acc.pop("cooldown_until", None)
                if acc.get("operator_state") == "spam":
                    acc["operator_state"] = "active"
                if acc.get("folder") == "temporary_restricted":
                    acc["folder"] = "active"
                acc["restriction_recovered_at"] = checked_at
                if hasattr(self.app, "audit_event"):
                    self.app.audit_event("spam_restriction_cleared", acc, {})
        elif status in {"limited", "temporary", "permanent"}:
            acc["spam_bot_clear_streak"] = 0
            acc["restriction_state"] = (
                "message_restricted_permanent" if status == "permanent" else "message_restricted"
            )
            acc["operator_state"] = "spam"
            acc["folder"] = "permanent_restricted" if status == "permanent" else "temporary_restricted"
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "SpamBot"
            acc["manual_review_required"] = True
            acc["status"] = (
                "🟡 Постоянное ограничение сообщений"
                if status == "permanent" else "🟡 Ограничение сообщений"
            )
            acc["restriction_detected_at"] = checked_at
            acc["adaptation_status"] = "paused"
            if hasattr(self.app, "audit_event"):
                self.app.audit_event(
                    "spam_restriction_detected", acc, {"spam_status": status}
                )
        elif status in {"unknown", "error"}:
            acc["spam_bot_clear_streak"] = 0
            if self.app.config_data.get("spam_fail_closed_unknown", True):
                acc["restriction_state"] = "spam_check_unknown"
                acc["outbound_paused"] = True
                acc["outbound_pause_reason"] = "SpamBotUnknown"
                acc["manual_review_required"] = True
                acc["status"] = "🟡 SpamBot: результат не подтверждён"
                acc["adaptation_status"] = "paused"

        if previous != status and hasattr(self.app, "audit_event"):
            self.app.audit_event(
                "spam_status_changed", acc, {"from": previous, "to": status}
            )
        return result

    @staticmethod
    def _profile_avatar_paths(acc_entry):
        root = AVATARS_DIR.resolve()
        resolved = []
        for relative_name in acc_entry.get("profile_avatar_files", []):
            try:
                candidate = (root / str(relative_name)).resolve()
                candidate.relative_to(root)
            except (ValueError, OSError):
                continue
            if candidate.is_file():
                resolved.append(candidate)
        return resolved

    def _allocated_avatar_files(self, acc_entry, country, gender, *, prior_only=False):
        """Return stable avatar reservations made by other accounts in the same pool."""
        accounts = list(self.app.config_data.get("accounts", []))
        try:
            current_index = next(
                index for index, account in enumerate(accounts)
                if account is acc_entry or str(account.get("id", "")) == str(acc_entry.get("id", ""))
            )
        except StopIteration:
            current_index = len(accounts)
        allocated = set()
        for index, account in enumerate(accounts):
            if account is acc_entry or str(account.get("id", "")) == str(acc_entry.get("id", "")):
                continue
            if prior_only and index >= current_index:
                continue
            if str(account.get("country", "") or "🌐 Другое") != country:
                continue
            if normalize_profile_gender(account.get("profile_gender")) != gender:
                continue
            for relative_name in account.get("profile_avatar_files", []):
                normalized = str(relative_name or "").replace("\\", "/").strip().casefold()
                if normalized:
                    allocated.add(normalized)
        return allocated

    def avatar_reservations(self, accounts=None):
        """Reserved avatar files per (country, gender) pool in one O(n) pass.

        ``_allocated_avatar_files`` rescans every account, so asking it once per
        table row turns one refresh into O(n^2).  A refresh needs every row at
        once, so the index is built here and sliced per account.
        """
        accounts = (
            accounts if accounts is not None else self.app.config_data.get("accounts", [])
        )
        pools = {}
        for account in accounts:
            files = {
                str(relative_name or "").replace("\\", "/").strip().casefold()
                for relative_name in account.get("profile_avatar_files", []) or []
            }
            files.discard("")
            if not files:
                continue
            key = (
                str(account.get("country", "") or "🌐 Другое"),
                normalize_profile_gender(account.get("profile_gender")),
            )
            pools.setdefault(key, set()).update(files)
        return pools

    @staticmethod
    def allocated_from_pool(reservations, acc_entry, country, gender):
        """Same answer as ``_allocated_avatar_files``, from the pool index."""
        pool = reservations.get(
            (country, normalize_profile_gender(gender)), ()
        )
        own = {
            str(relative_name or "").replace("\\", "/").strip().casefold()
            for relative_name in acc_entry.get("profile_avatar_files", []) or []
        }
        own.discard("")
        return set(pool) - own

    def ensure_profile_plan(
        self, acc_entry, current_first_name="", current_last_name="", *,
        force=False, gender_override="",
    ):
        """Create one stable visible-profile plan shared by preview and execution."""
        if force:
            for key in (
                "profile_gender", "profile_gender_source", "profile_target_name",
                "profile_target_bio", "profile_target_username", "profile_avatar_files",
                "profile_avatar_source", "profile_pack_custom", "profile_plan_created_at",
            ):
                acc_entry.pop(key, None)

        country = str(acc_entry.get("country", "") or "🌐 Другое")
        overwrite_name = bool(self.app.config_data.get("profile_overwrite_existing_name", False))
        existing_first = str(current_first_name or "").strip()
        existing_last = str(current_last_name or "").strip()
        if not existing_first and acc_entry.get("profile_identity_verified"):
            saved_parts = str(acc_entry.get("name", "") or "").strip().split(maxsplit=1)
            existing_first = saved_parts[0] if saved_parts else ""
            existing_last = saved_parts[1] if len(saved_parts) > 1 else ""

        requested_gender = normalize_profile_gender(gender_override)
        gender = requested_gender or normalize_profile_gender(acc_entry.get("profile_gender"))
        gender_source = str(acc_entry.get("profile_gender_source", "") or "")
        if gender not in {"male", "female"}:
            inferred = infer_profile_gender(existing_first, country) if existing_first else ""
            if inferred and not overwrite_name:
                gender, gender_source = inferred, "inferred_from_name"
            else:
                gender = choose_profile_gender(
                    self.app.config_data.get("profile_female_percent", 50)
                )
                gender_source = "configured_ratio"
        elif requested_gender:
            gender_source = "manual"
        acc_entry["profile_gender"] = gender
        acc_entry["profile_gender_source"] = gender_source or "saved"

        saved_target_name = str(acc_entry.get("profile_target_name", "") or "").strip()
        if existing_first and not overwrite_name:
            first_name, last_name = existing_first, existing_last
            target_name = " ".join(part for part in (first_name, last_name) if part).strip()
            name_source = "existing"
        elif saved_target_name:
            parts = saved_target_name.split(maxsplit=1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else ""
            target_name = saved_target_name
            name_source = "saved_plan"
        else:
            first_name, last_name = get_localized_name(country, gender)
            target_name = " ".join(part for part in (first_name, last_name) if part).strip()
            acc_entry["profile_target_name"] = target_name
            name_source = "profile_pack"

        pack = get_profile_pack(country, gender)
        if not pack.get("ready", False):
            missing = ", ".join(pack.get("missing_fields", [])) or "необходимые файлы"
            raise ValueError(
                f"Профиль-пак для {country} / {gender} не готов: {missing}. "
                "Автоматическая подстановка данных другого GEO отключена."
            )
        try:
            saved_plan_version = int(acc_entry.get("profile_plan_version", 0) or 0)
        except (TypeError, ValueError):
            saved_plan_version = 0
        if saved_plan_version < 4:
            # До v15.21 закреплённый BIO мог быть создан из удалённого общего
            # шаблона. Остальные части плана сохраняются, а BIO один раз
            # пересоздаётся из строгого пака страны и пола.
            acc_entry.pop("profile_target_bio", None)
        saved_bio = str(acc_entry.get("profile_target_bio", "") or "").strip()
        existing_bio = str(acc_entry.get("profile_bio", "") or "").strip()
        if existing_bio and not self.app.config_data.get("profile_overwrite_existing_bio", False):
            target_bio = existing_bio[:70]
            bio_source = "existing"
        elif saved_bio:
            target_bio = saved_bio[:70]
            bio_source = "saved_plan"
        else:
            bio_template = random.choice(pack["bios"])
            target_bio = process_spintax(bio_template)[:70]
            acc_entry["profile_target_bio"] = target_bio
            bio_source = "profile_pack"

        existing_username = str(acc_entry.get("username", "") or "").strip().lstrip("@")
        saved_username = str(acc_entry.get("profile_target_username", "") or "").strip().lstrip("@")
        if existing_username:
            target_username = existing_username
            username_source = "existing"
        elif saved_username:
            target_username = saved_username
            username_source = "saved_plan"
        else:
            candidates = generate_username_candidates(
                first_name, last_name, pack.get("username_templates"), count=1
            )
            target_username = candidates[0]
            acc_entry["profile_target_username"] = target_username
            username_source = "profile_pack"

        keep_existing_avatar = (
            acc_entry.get("profile_has_avatar") is True
            and not self.app.config_data.get("profile_overwrite_existing_avatar", False)
        )
        # Первый файл старого закреплённого набора был основной фотографией.
        # При миграции на v15.16 сохраняем именно его и отбрасываем остальные.
        saved_avatar_paths = self._profile_avatar_paths(acc_entry)[:1]
        if saved_avatar_paths:
            try:
                saved_relative = saved_avatar_paths[0].resolve().relative_to(
                    AVATARS_DIR.resolve()
                ).as_posix()
                if saved_relative.casefold() in self._allocated_avatar_files(
                    acc_entry, country, gender, prior_only=True
                ):
                    acc_entry["profile_avatar_files"] = []
                    saved_avatar_paths = []
                else:
                    acc_entry["profile_avatar_files"] = [saved_relative]
            except (ValueError, OSError):
                acc_entry["profile_avatar_files"] = []
                saved_avatar_paths = []
        else:
            acc_entry["profile_avatar_files"] = []
        avatar_paths = [] if keep_existing_avatar else saved_avatar_paths
        if not avatar_paths and not keep_existing_avatar:
            selected, avatar_source = select_profile_avatar_set(
                country, gender, count=1,
                exclude_files=self._allocated_avatar_files(acc_entry, country, gender),
            )
            avatar_paths = list(selected[:1])
            relative_names = []
            for selected_path in avatar_paths:
                try:
                    relative_names.append(selected_path.resolve().relative_to(AVATARS_DIR.resolve()).as_posix())
                except (ValueError, OSError):
                    continue
            acc_entry["profile_avatar_files"] = relative_names
            acc_entry["profile_avatar_source"] = avatar_source

        avatar_sets, _strict_avatar_source = avatar_sets_for_profile(country, gender)
        avatar_pool_size = sum(len(items) for items in avatar_sets)
        if keep_existing_avatar:
            avatar_status = "keep_existing"
        elif avatar_paths:
            avatar_status = "reserved"
        elif avatar_pool_size:
            avatar_status = "pool_exhausted"
        else:
            avatar_status = "missing_pool"

        acc_entry["profile_pack_custom"] = bool(pack.get("custom"))
        acc_entry["profile_plan_version"] = 4
        acc_entry.setdefault("profile_plan_created_at", time.strftime("%Y-%m-%d %H:%M:%S"))
        return {
            "country": country,
            "gender": gender,
            "gender_source": acc_entry.get("profile_gender_source", ""),
            "first_name": first_name,
            "last_name": last_name,
            "name": target_name,
            "name_source": name_source,
            "bio": target_bio,
            "bio_source": bio_source,
            "username": target_username,
            "username_source": username_source,
            "avatar_paths": avatar_paths,
            "avatar_files": [str(path.name) for path in avatar_paths],
            "avatar_source": acc_entry.get("profile_avatar_source", ""),
            "avatar_action": "keep_existing" if keep_existing_avatar else "use_plan",
            "avatar_status": avatar_status,
            "avatar_pool_size": avatar_pool_size,
            "custom_pack": bool(pack.get("custom")),
        }

    @staticmethod
    async def _delete_all_profile_photos(client):
        photos = list(await client.get_profile_photos("me"))
        deleted = 0
        for offset in range(0, len(photos), 100):
            chunk = photos[offset:offset + 100]
            if chunk:
                await client(functions.photos.DeletePhotosRequest(id=chunk))
                deleted += len(chunk)
        return deleted

    @staticmethod
    async def _set_privacy_mode(client, key, mode):
        normalized = str(mode or "no_change").strip().lower()
        if normalized == "no_change":
            return "unchanged"
        rule_types = {
            "everyone": types.InputPrivacyValueAllowAll,
            "contacts": types.InputPrivacyValueAllowContacts,
            "nobody": types.InputPrivacyValueDisallowAll,
        }
        rule_type = rule_types.get(normalized)
        if rule_type is None:
            raise ValueError(f"Неизвестный режим приватности: {mode}")
        await client(functions.account.SetPrivacyRequest(key=key, rules=[rule_type()]))
        return normalized

    async def refresh_presence(self, client, acc_entry):
        """Briefly mark the account online, then offline, using Telegram's official status API."""
        privacy_mode = str(
            self.app.config_data.get("presence_last_seen_privacy", "nobody") or "nobody"
        )
        if privacy_mode != "no_change":
            try:
                await self._set_privacy_mode(
                    client, types.InputPrivacyKeyStatusTimestamp(), privacy_mode
                )
                acc_entry["profile_privacy_last_seen"] = privacy_mode
            except ACCOUNT_STATUS_ERRORS:
                raise
            except Exception as exc:
                self.app.log(
                    f"⚠️ [{acc_entry.get('phone')}] Не удалось обновить приватность Last Seen: {exc}"
                )

        try:
            online_seconds = max(0.0, float(self.app.config_data.get("presence_online_seconds", 5)))
        except (TypeError, ValueError):
            online_seconds = 5.0
        await client(functions.account.UpdateStatusRequest(offline=False))
        try:
            if online_seconds > 0:
                await asyncio.sleep(online_seconds)
        finally:
            try:
                await client(functions.account.UpdateStatusRequest(offline=True))
            except Exception:
                pass

        now = time.time()
        acc_entry["presence_last_refresh_epoch"] = now
        acc_entry["presence_last_refresh_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.app.save_account_entry(acc_entry)
        return True

    async def apply_profile_maintenance(self, client, acc_entry, options):
        """Run explicit destructive profile actions selected in the profile dialog."""
        result = {}
        if options.get("delete_bio"):
            await client(functions.account.UpdateProfileRequest(about=""))
            acc_entry["profile_bio"] = ""
            acc_entry.pop("profile_target_bio", None)
            result["bio"] = "deleted"
        if options.get("delete_username"):
            await client(functions.account.UpdateUsernameRequest(username=""))
            acc_entry["username"] = ""
            acc_entry["profile_has_username"] = False
            acc_entry.pop("profile_target_username", None)
            result["username"] = "deleted"
        if options.get("delete_avatars"):
            result["avatars_deleted"] = await self._delete_all_profile_photos(client)
            acc_entry["profile_has_avatar"] = False
            acc_entry.pop("profile_avatar_files", None)
            acc_entry.pop("profile_avatar_source", None)
        phone_mode = str(options.get("phone_visibility", "no_change") or "no_change")
        invite_mode = str(options.get("invite_privacy", "no_change") or "no_change")
        call_mode = str(options.get("call_privacy", "no_change") or "no_change")
        result["phone_visibility"] = await self._set_privacy_mode(
            client, types.InputPrivacyKeyPhoneNumber(), phone_mode
        )
        result["invite_privacy"] = await self._set_privacy_mode(
            client, types.InputPrivacyKeyChatInvite(), invite_mode
        )
        result["call_privacy"] = await self._set_privacy_mode(
            client, types.InputPrivacyKeyPhoneCall(), call_mode
        )
        acc_entry["profile_privacy_phone"] = phone_mode
        acc_entry["profile_privacy_invites"] = invite_mode
        acc_entry["profile_privacy_calls"] = call_mode
        acc_entry["profile_maintenance_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.app.save_account_entry(acc_entry)
        return result

    async def _package_account(self, client, acc_entry):
        if self.app.config_data.get("test_mode", False):
            self.app.log(f"🧪 [{acc_entry['phone']}] Тест: оформление профиля не применено.")
            if hasattr(self.app, "audit_event"):
                self.app.audit_event("profile_setup_preview", acc_entry, {})
            return False
        try:
            if hasattr(self.app, "audit_event"):
                self.app.audit_event("profile_setup_started", acc_entry, {})
            self.app.log(f"📦 [{acc_entry['phone']}] Запуск авто-оформления профиля...")
            me = await client.get_me()

            components = {}
            current_first_name = str(getattr(me, "first_name", "") or "").strip()
            current_last_name = str(getattr(me, "last_name", "") or "").strip()
            current_bio = ""
            bio_read_ok = True
            try:
                full_user = await client(functions.users.GetFullUserRequest(me))
                current_bio = str(getattr(full_user.full_user, "about", "") or "").strip()
                acc_entry["profile_bio"] = current_bio[:70]
            except ACCOUNT_STATUS_ERRORS:
                raise
            except Exception as exc:
                bio_read_ok = False
                self.app.log(f"   ⚠️ Текущее BIO не прочитано: {exc}")

            has_avatar = bool(getattr(me, "photo", None)) and not isinstance(
                getattr(me, "photo", None), types.UserProfilePhotoEmpty
            )
            acc_entry["profile_has_avatar"] = has_avatar
            acc_entry["profile_has_username"] = bool(getattr(me, "username", None))
            if getattr(me, "username", None):
                acc_entry["username"] = f"@{me.username}"

            plan = self.ensure_profile_plan(
                acc_entry, current_first_name=current_first_name,
                current_last_name=current_last_name,
            )
            first_name = str(plan["first_name"] or "User")[:64]
            last_name = str(plan["last_name"] or "")[:64]
            overwrite_name = bool(self.app.config_data.get("profile_overwrite_existing_name", False))
            if current_first_name and not overwrite_name:
                components["name"] = "already_present"
            else:
                components["name"] = "configured"

            overwrite_bio = bool(self.app.config_data.get("profile_overwrite_existing_bio", False))
            bio_text = str(plan.get("bio", "") or "")[:70]
            profile_update = {}
            if components["name"] == "configured":
                profile_update.update({"first_name": first_name, "last_name": last_name})
            if not bio_read_ok and not overwrite_bio:
                components["bio"] = "skipped_unreadable"
            elif current_bio and not overwrite_bio:
                bio_text = current_bio[:70]
                components["bio"] = "already_present"
            elif bio_text:
                profile_update["about"] = bio_text
                components["bio"] = "configured"
            else:
                components["bio"] = "skipped_empty_template"

            if profile_update:
                await client(functions.account.UpdateProfileRequest(**profile_update))
            acc_entry["name"] = " ".join(part for part in (first_name, last_name) if part).strip()
            if bio_text:
                acc_entry["profile_bio"] = bio_text
            self.app.log(f"   ✓ Имя профиля: {acc_entry['name']}")
            if components["bio"] == "configured":
                self.app.log(f"   ✓ Установлено BIO: {bio_text}")
            elif components["bio"] == "already_present":
                self.app.log("   ✓ Существующее BIO сохранено")

            if not me.username:
                username_configured = False
                username_attempts = max(1, int(self.app.config_data.get("profile_username_attempts", 5)))
                pack = get_profile_pack(acc_entry.get("country", ""), plan["gender"])
                candidates = [str(plan.get("username", "") or "").lstrip("@")]
                candidates.extend(generate_username_candidates(
                    first_name, last_name, pack.get("username_templates"),
                    count=username_attempts,
                ))
                tried = set()
                for new_user in candidates:
                    if not new_user or new_user in tried or len(tried) >= username_attempts:
                        continue
                    tried.add(new_user)
                    try:
                        await client(functions.account.UpdateUsernameRequest(username=new_user))
                        self.app.log(f"   ✓ Установлен юзернейм: @{new_user}")
                        acc_entry["username"] = f"@{new_user}"
                        acc_entry["profile_target_username"] = new_user
                        acc_entry["profile_has_username"] = True
                        username_configured = True
                        break
                    except (UsernameOccupiedError, UsernameInvalidError):
                        continue
                components["username"] = "configured" if username_configured else "retry_required"
            else:
                acc_entry["username"] = f"@{me.username}"
                acc_entry["profile_has_username"] = True
                components["username"] = "already_present"

            # Защитный срез гарантирует одну аватарку даже для вручную
            # изменённого или старого плана с несколькими файлами.
            avatar_files = list(plan.get("avatar_paths", []))[:1]
            overwrite_avatar = bool(self.app.config_data.get("profile_overwrite_existing_avatar", False))
            if has_avatar and not overwrite_avatar:
                components["avatar"] = "already_present"
                self.app.log("   ✓ Существующая аватарка сохранена")
            elif avatar_files:
                try:
                    if has_avatar and overwrite_avatar:
                        await self._delete_all_profile_photos(client)
                    avatar_path = avatar_files[0]
                    uploaded_file = await client.upload_file(str(avatar_path))
                    await client(functions.photos.UploadProfilePhotoRequest(file=uploaded_file))
                    self.app.log("   ✓ Установлена одна аватарка")
                    acc_entry["profile_has_avatar"] = True
                    acc_entry["profile_photo_count"] = 1
                    components["avatar"] = "configured"
                except ACCOUNT_STATUS_ERRORS:
                    raise
                except Exception as exc:
                    components["avatar"] = "failed"
                    self.app.log(f"   ⚠️ Аватар не установлен: {exc}")
            elif has_avatar:
                components["avatar"] = "already_present"
                self.app.log("   ✓ Существующая аватарка сохранена: новых файлов нет")
            else:
                components["avatar"] = "skipped_no_files"
                self.app.log("   ℹ️ Аватар пропущен: папка avatars пуста.")

            if self.app.config_data.get("profile_apply_privacy", True):
                try:
                    await self._set_privacy_mode(
                        client, types.InputPrivacyKeyPhoneCall(), "nobody"
                    )
                    await self._set_privacy_mode(
                        client, types.InputPrivacyKeyChatInvite(), "nobody"
                    )
                    phone_visibility = str(
                        self.app.config_data.get("profile_phone_visibility", "no_change")
                    )
                    await self._set_privacy_mode(
                        client, types.InputPrivacyKeyPhoneNumber(), phone_visibility
                    )
                    last_seen_visibility = str(
                        self.app.config_data.get("presence_last_seen_privacy", "nobody") or "nobody"
                    )
                    await self._set_privacy_mode(
                        client, types.InputPrivacyKeyStatusTimestamp(), last_seen_visibility
                    )
                    acc_entry["profile_privacy_calls"] = "nobody"
                    acc_entry["profile_privacy_invites"] = "nobody"
                    acc_entry["profile_privacy_phone"] = phone_visibility
                    acc_entry["profile_privacy_last_seen"] = last_seen_visibility
                    self.app.log("   ✓ Приватность настроена")
                    components["privacy"] = "configured"
                except ACCOUNT_STATUS_ERRORS:
                    raise
                except Exception as exc:
                    components["privacy"] = "failed"
                    self.app.log(f"   ⚠️ Приватность не изменена: {exc}")
            else:
                components["privacy"] = "skipped_disabled"

            mandatory_ok = (
                components.get("username") in ("configured", "already_present")
                and components.get("avatar") != "failed"
            )
            acc_entry["profile_components"] = components
            acc_entry["profile_checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            acc_entry["is_packaged"] = bool(mandatory_ok)
            if mandatory_ok:
                acc_entry.pop("profile_retry_after", None)
            else:
                try:
                    retry_minutes = max(0.0, float(self.app.config_data.get("profile_retry_minutes", 60)))
                except (TypeError, ValueError):
                    retry_minutes = 60.0
                acc_entry["profile_retry_after"] = time.time() + retry_minutes * 60
            self.app.save_account_entry(acc_entry)
            event_name = "profile_setup_completed" if mandatory_ok else "profile_setup_partial"
            if hasattr(self.app, "audit_event"):
                self.app.audit_event(event_name, acc_entry, {"components": components})
            if mandatory_ok:
                self.app.log(f"✅ [{acc_entry['phone']}] Оформление профиля завершено.")
            else:
                self.app.log(
                    f"⚠️ [{acc_entry['phone']}] Оформление неполное; "
                    f"повтор через {max(0.0, float(self.app.config_data.get('profile_retry_minutes', 60)))} мин."
                )
            return mandatory_ok
        except Exception as e:
            self.app.log(f"❌ [{acc_entry['phone']}] Ошибка упаковки: {e}")
            raise

    async def _login_manual(self, phone, account_name, new_2fa_password, login_state):
        phone_digits = "".join(char for char in str(phone or "") if char.isdigit())
        if not str(phone or "").strip().startswith("+") or not 7 <= len(phone_digits) <= 15:
            raise ValueError("Номер должен быть указан в международном формате, например +380501234567")
        phone = f"+{phone_digits}"
        duplicate_account = next(
            (
                account for account in self.app.config_data.get("accounts", [])
                if "".join(
                    char for char in str(account.get("phone", "")) if char.isdigit()
                ) == phone_digits
            ),
            None,
        )
        if duplicate_account is not None:
            raise RuntimeError(
                f"Аккаунт {phone} уже есть в базе: "
                f"{duplicate_account.get('session') or duplicate_account.get('id')}"
            )
        geo = detect_country_by_phone(phone)
        session_name = canonical_session_reference(phone, geo)
        session_file = session_artifact_paths(session_name)[0]
        session_file.parent.mkdir(parents=True, exist_ok=True)
        session_existed = session_file.exists()
        client_profile = generate_client_profile(
            country_name=geo,
            client_type=self.app.config_data.get("default_client_type", "telegram_android"),
            api_pools=self.app.config_data.get("api_pools", []),
            source="manual_login",
        )
        fp = fingerprint_from_client_profile(client_profile)
        api_profile = api_from_client_profile(client_profile)
        temporary_account = {
            "id": f"login-{session_name}",
            "phone": phone,
            "country": geo,
            "session": session_name,
            "client_profile": client_profile,
            "fingerprint": fp,
            "api_profile": api_profile,
            "proxy_id": "",
            "proxy": "",
            "proxy_required": False,
        }
        if self.app.config_data.get("proxy_auto_assign_by_geo", True):
            proxy_str, _, proxy_id = self._get_proxy_by_geo(
                geo, account=temporary_account
            )
        else:
            proxy_str, proxy_id = "", ""
        proxy_required = bool(proxy_str) or bool(
            self.app.config_data.get("proxy_require_for_new_accounts", False)
        )
        if proxy_required and not proxy_str:
            raise RuntimeError(
                f"Для {geo} нет свободного включённого прокси, а прямой вход запрещён"
            )
        temporary_account["proxy_required"] = proxy_required
        if proxy_id:
            await self.ensure_account_proxy_identity(
                temporary_account, force=True, persist=False
            )
            proxy_str = str(temporary_account.get("proxy", "") or "")

        client = self.create_client(
            session_name,
            proxy_str=proxy_str,
            fp_params=fp,
            api_profile=api_profile
        )
        lock = self.session_lock(session_name)

        async with lock:
            existing_client = self._clients.pop(session_name, None)
            self._persistent_sessions.discard(session_name)
            if existing_client and existing_client.is_connected():
                await existing_client.disconnect()

            login_twofa_password = ""
            login_succeeded = False
            reserved_proxy_id = ""
            proxy_connected_ok = False
            try:
                reserved_proxy_id = await self._acquire_proxy_connection(
                    temporary_account, session_name,
                    cancel_check=lambda: bool(login_state.get("cancelled")),
                )
                connect_started = time.monotonic()
                await client.connect()
                proxy_connected_ok = True
                if reserved_proxy_id:
                    self._mark_proxy_result(
                        reserved_proxy_id,
                        ok=True,
                        latency_ms=max(1, int((time.monotonic() - connect_started) * 1000))
                )
                if not await client.is_user_authorized():
                    sent_code = await client.send_code_request(phone)
                    code_status = "Код отправлен. Введите его ниже."
                    invalid_code_attempts = 0
                    requires_2fa = False
                    while True:
                        login_state.update({"code": None, "resend": False})
                        self.app.after(
                            0,
                            lambda status=code_status: self.app.show_login_code_dialog(
                                phone, login_state, status
                            ),
                        )
                        while login_state.get("code") is None and not login_state.get("resend"):
                            if getattr(self.app, "_closing", False):
                                login_state["cancelled"] = True
                                raise RuntimeError("Программа закрывается; вход отменён.")
                            if login_state.get("cancelled"):
                                raise RuntimeError("Авторизация отменена пользователем.")
                            await asyncio.sleep(0.2)

                        if login_state.get("resend"):
                            sent_code = await client.send_code_request(phone)
                            code_status = "Новый код отправлен. Введите последний полученный код."
                            continue
                        try:
                            await client.sign_in(
                                phone=phone,
                                code=login_state["code"],
                                phone_code_hash=getattr(sent_code, "phone_code_hash", None),
                            )
                            break
                        except SessionPasswordNeededError:
                            requires_2fa = True
                            break
                        except PhoneCodeInvalidError:
                            invalid_code_attempts += 1
                            if invalid_code_attempts >= 5:
                                raise RuntimeError(
                                    "Код введён неверно пять раз. Запустите вход заново."
                                )
                            code_status = (
                                f"Код не подошёл. Осталось попыток: {5 - invalid_code_attempts}."
                            )
                        except PhoneCodeExpiredError:
                            sent_code = await client.send_code_request(phone)
                            code_status = "Срок кода истёк. Новый код уже отправлен."
                            invalid_code_attempts = 0

                    if requires_2fa:
                        password_status = "Введите действующий облачный пароль Telegram."
                        invalid_password_attempts = 0
                        while True:
                            login_state["password"] = None
                            self.app.after(
                                0,
                                lambda status=password_status: self.app.show_2fa_dialog(
                                    login_state, status
                                ),
                            )
                            while login_state.get("password") is None:
                                if getattr(self.app, "_closing", False):
                                    login_state["cancelled"] = True
                                    raise RuntimeError("Программа закрывается; вход отменён.")
                                if login_state.get("cancelled"):
                                    raise RuntimeError("Авторизация отменена пользователем.")
                                await asyncio.sleep(0.2)
                            login_twofa_password = login_state["password"]
                            try:
                                await client.sign_in(password=login_twofa_password)
                                break
                            except PasswordHashInvalidError:
                                invalid_password_attempts += 1
                                if invalid_password_attempts >= 5:
                                    raise RuntimeError(
                                        "Пароль 2FA введён неверно пять раз. Запустите вход заново."
                                    )
                                password_status = (
                                    "Пароль не подошёл. Осталось попыток: "
                                    f"{5 - invalid_password_attempts}."
                                )

                    if not await client.is_user_authorized():
                        raise RuntimeError("Telegram не подтвердил авторизацию")

                me = await client.get_me()
                current_name = " ".join(
                    part for part in (
                        str(getattr(me, "first_name", "") or "").strip(),
                        str(getattr(me, "last_name", "") or "").strip()
                    ) if part
                ).strip()
                target_twofa = str(self.app.config_data.get("ap_custom_2fa_pwd", "1") or "1")
                managed_verified = bool(login_twofa_password and login_twofa_password == target_twofa)
                entry = {
                    **temporary_account,
                    "id": str(me.id), "name": account_name or current_name or phone, "phone": phone,
                    "telegram_user_id": str(me.id),
                    "country": geo, "username": f"@{me.username}" if me.username else "",
                    "profile_has_username": bool(me.username),
                    "profile_has_avatar": bool(getattr(me, "photo", None)) and not isinstance(
                        getattr(me, "photo", None), types.UserProfilePhotoEmpty
                    ),
                    "session": session_name, "proxy": proxy_str or "", "proxy_id": proxy_id or "",
                    "session_storage_folder": session_name.split("/", 1)[0],
                    "session_organized": True,
                    "proxy_assignment_done": True,
                    "proxy_required": proxy_required,
                    "connection_mode": "proxy" if proxy_str else "direct",
                    "status": "🟢 Валид",
                    "device_info": f"{fp['device_model']} ({fp['system_version']})",
                    "fingerprint": fp, "api_profile": api_profile,
                    "client_profile": client_profile,
                    "client_profile_status": "locked",
                    "client_profile_error": "",
                    "client_profile_signature": client_profile.get("signature", ""),
                    "client_profile_locked": True,
                    "is_packaged": False,
                    "lifecycle_stage": "added",
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "age_started_epoch": time.time(),
                    "twoFA": login_twofa_password,
                    "twofa_status": "unknown",
                    "is_2fa_set": False,
                    "twofa_password_known": bool(login_twofa_password),
                    "twofa_managed": managed_verified,
                    "twofa_managed_verified": managed_verified,
                    "profile_identity_verified": True
                }
                await self.refresh_twofa_state(client, entry)
                if proxy_id:
                    try:
                        await self.observe_proxy_authorization(client, entry)
                    except Exception as proxy_observation_error:
                        entry["last_proxy_observation_error"] = str(proxy_observation_error)[:500]
                self.app.save_account_entry(entry)
                if hasattr(self.app, "audit_event"):
                    self.app.audit_event("account_added_by_login", entry, {})
                login_succeeded = True
                return entry
            except Exception as exc:
                if reserved_proxy_id and not proxy_connected_ok:
                    self._mark_proxy_result(
                        reserved_proxy_id, ok=False, error=exc
                    )
                raise
            finally:
                try:
                    if client.is_connected():
                        await client.disconnect()
                except Exception as disconnect_error:
                    self.app.log(f"⚠️ Не удалось закрыть временное соединение входа: {disconnect_error}")
                await self._release_proxy_connection(session_name)
                if not login_succeeded and not session_existed:
                    for path in session_artifact_paths(session_name)[:4]:
                        try:
                            if path.is_file():
                                path.unlink()
                        except OSError:
                            pass

    def start_manual_login(self, phone, account_name, new_2fa_password=""):
        if getattr(self.app, "_manual_login_running", False):
            self.app.messagebox.showinfo("Вход выполняется", "Дождитесь завершения текущего входа.")
            return False
        self.app._manual_login_running = True
        login_state = {"code": None, "password": None, "cancelled": False}

        async def _task():
            try:
                async with self.global_operation_slot(
                    cancel_check=lambda: bool(login_state.get("cancelled"))
                ):
                    result = await self._login_manual(phone, account_name, new_2fa_password, login_state)
                if not getattr(self.app, "_closing", False):
                    self.app.after(0, lambda: self.app.messagebox.showinfo("Успех", f"Аккаунт {result.get('phone')} добавлен!"))
            except Exception as exc:
                if not getattr(self.app, "_closing", False):
                    self.app.after(0, lambda e=str(exc): self.app.messagebox.showerror("Ошибка", str(e)))
            finally:
                self.app._manual_login_running = False
        self._manual_login_future = bg_worker.submit(_task())
        if hasattr(self.app, "_track_background_future"):
            self.app._track_background_future("manual_login", self._manual_login_future)
        return True
        
    @staticmethod
    def _managed_contact_queue_id(account):
        return str(account.get("phone") or account.get("session") or account.get("id") or "").strip()

    def _managed_pair_is_mutual_contact(self, account_a, account_b):
        queue = getattr(self.app, "contact_queue", None)
        if queue is None:
            return False
        a_id = self._managed_contact_queue_id(account_a)
        b_id = self._managed_contact_queue_id(account_b)
        if not a_id or not b_id or a_id == b_id:
            return False
        forward = queue.operation_for(a_id, b_id)
        reverse = queue.operation_for(b_id, a_id)
        return bool(
            forward is not None and reverse is not None
            and getattr(forward.status, "value", str(forward.status)) == "success"
            and getattr(reverse.status, "value", str(reverse.status)) == "success"
        )

    def _managed_ai_inside_work_window(self):
        start_text = str(self.app.config_data.get("autopilot_window_start", "12:00") or "12:00")
        end_text = str(self.app.config_data.get("autopilot_window_end", "20:00") or "20:00")
        try:
            sh, sm = (int(x) for x in start_text.split(":", 1))
            eh, em = (int(x) for x in end_text.split(":", 1))
        except (TypeError, ValueError):
            sh, sm, eh, em = 12, 0, 20, 0
        now = time.localtime()
        current = now.tm_hour * 60 + now.tm_min
        start = sh * 60 + sm
        end = eh * 60 + em
        if start == end:
            return True
        if start < end:
            return start <= current < end
        return current >= start or current < end

    def _managed_ai_next_pair_start(self):
        min_minutes = max(0, int(self.app.config_data.get("ai_managed_pair_cooldown_min_minutes", 20) or 0))
        max_minutes = max(0, int(self.app.config_data.get("ai_managed_pair_cooldown_max_minutes", 60) or 0))
        min_minutes, max_minutes = sorted((min_minutes, max_minutes))
        return time.time() + random.uniform(min_minutes * 60.0, max_minutes * 60.0)

    def _finish_managed_ai_pair(self, account_a, account_b, reason):
        state = getattr(self.app, "managed_ai_dialogs", None)
        if state is None:
            return
        state.finish_pair(
            account_a, account_b,
            reason=reason,
            next_start_at=self._managed_ai_next_pair_start(),
        )

    @staticmethod
    def _managed_ai_datetime_is_today(value):
        """Compare a Telegram message datetime with the manager's local calendar day."""
        if not isinstance(value, datetime):
            return False
        local_now = datetime.now().astimezone()
        if value.tzinfo is None:
            # Telethon message dates are UTC. Keep the comparison correct even
            # if an older/alternate client returns a naive datetime.
            value = value.replace(tzinfo=timezone.utc)
        try:
            return value.astimezone(local_now.tzinfo).date() == local_now.date()
        except (OSError, OverflowError, ValueError):
            return False

    async def _managed_pair_has_messages_today(self, client, peer_user_id):
        """Return whether this real Telegram dialog already has a message today.

        One latest message is sufficient: if the newest message predates today,
        then the dialog has had no traffic today. A history lookup failure returns
        None so the scheduled start can retry later instead of guessing.
        """
        try:
            messages = await client.get_messages(int(peer_user_id), limit=1)
            if not messages:
                return False
            latest = messages[0]
            return self._managed_ai_datetime_is_today(getattr(latest, "date", None))
        except Exception as exc:
            self.app.log(f"⚠️ AI↔AI: не удалось проверить последнее сообщение пары: {exc}")
            return None

    def _ai_typing_enabled(self):
        return bool(
            self.app.config_data.get("ai_typing_enabled", True)
            and not self.app.config_data.get("test_mode", False)
        )

    async def _ai_read_pause(self):
        if not self._ai_typing_enabled():
            return
        try:
            delay_min = max(0.0, float(self.app.config_data.get("ai_typing_read_delay_min", 1) or 0))
            delay_max = max(0.0, float(self.app.config_data.get("ai_typing_read_delay_max", 3) or 0))
        except (TypeError, ValueError):
            delay_min, delay_max = 1.0, 3.0
        delay_min, delay_max = sorted((delay_min, delay_max))
        delay_left = random.uniform(delay_min, delay_max)
        while delay_left > 0 and self._ai_responder_running:
            step = min(0.25, delay_left)
            await asyncio.sleep(step)
            delay_left -= step

    def _ai_target_typing_seconds(self, text):
        try:
            chars_per_second = max(
                1.0, float(self.app.config_data.get("ai_typing_chars_per_second", 7) or 7)
            )
            minimum = max(0.0, float(self.app.config_data.get("ai_typing_min_seconds", 2) or 0))
            maximum = max(minimum, float(self.app.config_data.get("ai_typing_max_seconds", 10)))
        except (TypeError, ValueError):
            chars_per_second, minimum, maximum = 7.0, 2.0, 10.0
        visible_chars = max(1, len(str(text or "").strip()))
        # A small random variation prevents every equally-sized reply from using
        # exactly the same typing duration.
        speed = chars_per_second * random.uniform(0.88, 1.15)
        duration = visible_chars / max(1.0, speed)
        return max(minimum, min(maximum, duration))

    @asynccontextmanager
    async def _telegram_typing_action(self, client, peer):
        action = None
        if self._ai_typing_enabled():
            try:
                action = client.action(peer, "typing")
                await action.__aenter__()
            except Exception:
                action = None
        try:
            yield
        finally:
            if action is not None:
                try:
                    await action.__aexit__(None, None, None)
                except Exception:
                    pass

    async def _generate_ai_with_typing(self, client, peer, incoming_text, system_prompt, *, history=None):
        if not self._ai_typing_enabled():
            return await self.ai_router.generate(incoming_text, system_prompt, history=history)

        await self._ai_read_pause()
        if not self._ai_responder_running:
            return "", "AI responder stopped before typing"

        typing_started = time.monotonic()
        async with self._telegram_typing_action(client, peer):
            reply, error_text = await self.ai_router.generate(
                incoming_text, system_prompt, history=history
            )
            if not error_text and reply and self._ai_responder_running:
                target = self._ai_target_typing_seconds(reply)
                remaining = max(0.0, target - (time.monotonic() - typing_started))
                while remaining > 0 and self._ai_responder_running:
                    step = min(0.25, remaining)
                    await asyncio.sleep(step)
                    remaining -= step
            return reply, error_text

    @staticmethod
    def _managed_ai_daypart_text():
        hour = datetime.now().hour
        if 5 <= hour < 12:
            return "утро"
        if 12 <= hour < 18:
            return "день"
        if 18 <= hour < 23:
            return "вечер"
        return "ночь"

    async def start_scheduled_managed_ai_dialog(self, account_a, account_b, initiator_session):
        """Start exactly the managed AI pair chosen by AutopilotScheduler.

        Pair selection and start time are decided by the persistent scheduler.
        This method only revalidates the stored plan and sends the first message;
        it never substitutes another pair when the scheduled one is unavailable.
        """
        if not self.app.config_data.get("ai_managed_dialogs_enabled", False):
            return {"result": "cancel", "error": "AI-диалоги между аккаунтами выключены"}
        if not getattr(self.app, "_safe_mode_running", False):
            return {"result": "not_due", "retry_at": datetime.now() + timedelta(minutes=5), "error": "Автопилот не активен"}
        if not self._managed_ai_inside_work_window():
            return {"result": "not_due", "retry_at": datetime.now() + timedelta(minutes=15), "error": "вне рабочего окна"}
        if not self._ai_responder_running:
            return {"result": "not_due", "retry_at": datetime.now() + timedelta(minutes=1), "error": "AI-автоответчик ещё не готов"}

        state = getattr(self.app, "managed_ai_dialogs", None)
        if state is None:
            return {"result": "cancel", "error": "managed AI state unavailable"}
        if not self._managed_pair_is_mutual_contact(account_a, account_b):
            return {"result": "cancel", "error": "аккаунты больше не являются взаимной контактной парой"}

        max_active_pairs = max(1, int(self.app.config_data.get("ai_managed_max_active_pairs", 5) or 5))
        if state.active_pairs_count() >= max_active_pairs:
            return {"result": "not_due", "retry_at": datetime.now() + timedelta(minutes=5), "error": "достигнут лимит активных AI-пар"}
        if not state.can_begin_pair(account_a, account_b):
            pair = state.pair_state(account_a, account_b)
            try:
                next_start_at = float(pair.get("next_start_at", 0) or 0)
            except (TypeError, ValueError):
                next_start_at = 0.0
            if next_start_at > time.time():
                try:
                    retry_at = datetime.fromtimestamp(next_start_at)
                except (OSError, OverflowError, ValueError):
                    retry_at = datetime.now() + timedelta(minutes=15)
                return {"result": "not_due", "retry_at": retry_at, "error": "пара ожидает cooldown"}
            return {"result": "cancel", "error": "пара занята или исчерпан дневной бюджет"}

        a_session = str(account_a.get("session", ""))
        b_session = str(account_b.get("session", ""))
        initiator_session = str(initiator_session or a_session)
        if initiator_session == b_session:
            initiator, receiver = account_b, account_a
        else:
            initiator, receiver = account_a, account_b
            initiator_session = a_session
        receiver_session = str(receiver.get("session", ""))

        # The responder is started/maintained just before scheduler execution,
        # but attaching many Telethon clients can take a few seconds. Preserve
        # the concrete scheduled slot by waiting briefly instead of immediately
        # throwing the task back into the random window scheduler.
        attach_deadline = time.monotonic() + 20.0
        initiator_handler = self._ai_handlers.get(initiator_session)
        receiver_handler = self._ai_handlers.get(receiver_session)
        while self._ai_responder_running and (not initiator_handler or not receiver_handler) and time.monotonic() < attach_deadline:
            await asyncio.sleep(0.5)
            initiator_handler = self._ai_handlers.get(initiator_session)
            receiver_handler = self._ai_handlers.get(receiver_session)
        if not initiator_handler or not receiver_handler:
            return {"result": "not_due", "retry_at": datetime.now() + timedelta(minutes=1), "error": "AI-клиенты пары ещё не подключены"}
        client = initiator_handler[0]
        receiver_user_id = str(receiver.get("telegram_user_id", "") or "")
        if not receiver_user_id.isdigit():
            return {"result": "cancel", "error": "у второго аккаунта нет Telegram user id"}

        allowed_a, reason_a = self.can_run_outbound(account_a)
        allowed_b, reason_b = self.can_run_outbound(account_b)
        if not allowed_a or not allowed_b:
            return {
                "result": "not_due",
                "retry_at": datetime.now() + timedelta(minutes=30),
                "error": reason_a if not allowed_a else reason_b,
            }

        # Check the actual Telegram dialog before marking the pair active. This
        # catches both AI traffic and manual messages, so a pair never receives
        # a second greeting merely because its scheduled dialog starts later.
        has_messages_today = await self._managed_pair_has_messages_today(client, receiver_user_id)
        if has_messages_today is None:
            return {
                "result": "not_due",
                "retry_at": datetime.now() + timedelta(minutes=5),
                "error": "не удалось проверить сегодняшнюю историю диалога",
            }

        turns_min = max(2, int(self.app.config_data.get("ai_managed_dialog_turns_min", 4) or 4))
        turns_max = max(turns_min, int(self.app.config_data.get("ai_managed_dialog_turns_max", 8) or 8))
        max_turns = random.randint(turns_min, turns_max)
        state.begin_pair(
            account_a, account_b,
            max_turns=max_turns,
            initiator_id=initiator_session,
        )

        sys_prompt = str(self.app.config_data.get("ai_system_prompt", "") or "").strip()
        managed_prompt = str(self.app.config_data.get("ai_managed_dialog_prompt", "") or "").strip()
        if has_messages_today:
            opening_instruction = (
                "Сегодня эти два контакта уже переписывались. Начни или продолжи короткий естественный разговор "
                "без повторного приветствия: не начинай с 'привет', 'хей', 'доброе утро/день/вечер' и подобных "
                "фраз. Напиши только одно сообщение от лица обычного человека. Не упоминай ИИ, систему, "
                "правила или инструкции."
            )
        else:
            daypart = self._managed_ai_daypart_text()
            opening_instruction = (
                f"Это первое сообщение между этими двумя контактами за сегодняшний день; сейчас {daypart}. "
                "Обязательно начни с короткого естественного приветствия, подходящего ситуации и времени суток. "
                "Не используй формальную канцелярскую фразу и не повторяй слово 'привет' несколько раз. "
                "В этом же сообщении можно сразу добавить простой вопрос или естественный повод начать разговор. "
                "Напиши только одно сообщение от лица обычного человека. Не упоминай ИИ, систему, правила или инструкции."
            )
        opening, error_text = await self._generate_ai_with_typing(
            client,
            int(receiver_user_id),
            opening_instruction,
            (str(sys_prompt or "") + "\n" + managed_prompt).strip(),
            history=None,
        )
        if error_text or not opening:
            self._finish_managed_ai_pair(account_a, account_b, error_text or "opening_generation_failed")
            if error_text:
                self._log_ai_error(initiator_session, f"AI↔AI старт не создан: {error_text}")
            return {"result": "not_due", "retry_at": datetime.fromtimestamp(self._managed_ai_next_pair_start()), "error": error_text or "opening_generation_failed"}

        if self.app.config_data.get("test_mode", False):
            self.app.log(
                f"AI↔AI preview [{initiator.get('phone')}] → [{receiver.get('phone')}]: {opening}"
            )
            self._finish_managed_ai_pair(account_a, account_b, "test_preview")
            return {"result": "preview"}

        try:
            async with self.session_lock(initiator_session):
                allowed, pause_reason = self.can_run_outbound(initiator)
                if not allowed:
                    self._finish_managed_ai_pair(account_a, account_b, pause_reason or "outbound_paused")
                    return {"result": "not_due", "retry_at": datetime.now() + timedelta(minutes=30), "error": pause_reason or "outbound_paused"}
                await client.send_message(int(receiver_user_id), opening)
            pair = state.record_pair_message(initiator, receiver)
            self._append_ai_history(
                initiator_session, int(receiver_user_id),
                "Начало AI↔AI диалога", opening,
            )
            if hasattr(self.app, "audit_event"):
                self.app.audit_event(
                    "ai_managed_dialog_started", initiator,
                    {
                        "peer": str(receiver.get("phone", "")),
                        "max_turns": int(pair.get("max_turns", max_turns)),
                        "source": "autopilot_scheduler",
                        "first_pair_message_today": not has_messages_today,
                    },
                )
            self.app.log(
                f"🤝 AI↔AI старт по расписанию: [{initiator.get('phone')}] → [{receiver.get('phone')}] "
                f"· реплик максимум {pair.get('max_turns', max_turns)} "
                f"· {'первое сообщение дня с приветствием' if not has_messages_today else 'без повторного приветствия'}"
            )
            if int(pair.get("turns", 0) or 0) >= int(pair.get("max_turns", max_turns) or max_turns):
                self._finish_managed_ai_pair(account_a, account_b, "turn_limit")
            return {"result": "success"}
        except Exception as exc:
            self._finish_managed_ai_pair(account_a, account_b, f"send_error:{exc}")
            if isinstance(exc, ACCOUNT_STATUS_ERRORS):
                self.save_error_status(initiator, exc)
            self._log_ai_error(initiator_session, f"Ошибка старта AI↔AI: {exc}")
            return {"result": "retry", "retry_at": datetime.now() + timedelta(minutes=15), "error": str(exc)}

    def start_ai_responder(self, silent=False):
        if self._ai_responder_running:
            if not silent:
                self.app.messagebox.showinfo("Информация", "AI-Автоответчик уже запущен.")
            return True

        valid_accs = [
            a for a in self.app.config_data.get("accounts", [])
            if "Валид" in a.get("status", "") and a.get("lifecycle_stage") == "ready"
        ]
        if not valid_accs:
            if not silent:
                self.app.messagebox.showwarning("Внимание", "Нет валидных аккаунтов!")
            else:
                self.app.log("⏸ AI не запущен: нет валидных аккаунтов.")
            return False
        if not self.ai_router.is_configured():
            if not silent:
                self.app.messagebox.showwarning(
                    "Внимание",
                    "AI не настроен. Включите хотя бы один источник: OpenRouter FREE, локальный Ollama "
                    "или дешёвый fallback."
                )
            else:
                self.app.log("⏸ AI не запущен: нет настроенного AI-провайдера.")
            return False
        self._ai_responder_running = True
        self._ai_responder_sessions = set()
        
        async def _task():
            managed_accounts_by_user_id = {
                int(acc["telegram_user_id"]): acc
                for acc in self.app.config_data.get("accounts", [])
                if str(acc.get("telegram_user_id", "")).isdigit()
            }
            managed_user_ids = set(managed_accounts_by_user_id)
            try:
                self.app.log("🤖 Запуск AI-Автоответчика: ответы только контактам Telegram...")
                sys_prompt = self.app.config_data.get("ai_system_prompt")
                
                clients = []
                clients_by_session = {}
                accounts_by_session = {}
                for acc in valid_accs:
                    if not self._ai_responder_running:
                        break
                    allowed, reason = self.can_run_outbound(acc)
                    if not allowed:
                        self.app.log(f"⏸ [{acc.get('phone')}] AI пропущен: {reason}")
                        continue
                    proxy_id = str(acc.get("proxy_id", "") or "")
                    session_name = str(acc.get("session", "") or "")
                    if proxy_id:
                        capacity = self.proxy_capacity_snapshot(proxy_id)
                        if (
                            capacity["active"] >= capacity["limit"]
                            and session_name not in self._proxy_session_assignments
                        ):
                            self.app.log(
                                f"⏸ [{acc.get('phone')}] AI пропущен: лимит постоянных "
                                f"Session прокси {capacity['active']}/{capacity['limit']}. "
                                "Увеличьте «Одновременно подключённых Session» "
                                "в карточке Sticky-шлюза."
                            )
                            continue
                    try:
                        stop_requested = lambda: not self._ai_responder_running
                        async with self.global_operation_slot(cancel_check=stop_requested):
                            async with self.account_client(
                                acc, keep_connected=True, cancel_check=stop_requested
                            ) as client:
                                account = acc
                                me = await client.get_me()
                                if not me:
                                    raise RuntimeError("Сессия не авторизована")
                                managed_user_ids.add(int(me.id))
                                managed_accounts_by_user_id[int(me.id)] = account
                                account["telegram_user_id"] = str(me.id)
                                self.app.save_account_entry(account)

                                async def handler(event, account=account):
                                    if not self._ai_responder_running or not event.is_private:
                                        return

                                    incoming_text = str(event.raw_text or "").strip()
                                    sender_id = event.sender_id
                                    if not incoming_text or not sender_id:
                                        return
                                    sender_id_int = int(sender_id)
                                    managed_sender = managed_accounts_by_user_id.get(sender_id_int)
                                    managed_dialog = managed_sender is not None
                                    if managed_dialog:
                                        if not self.app.config_data.get("ai_managed_dialogs_enabled", False):
                                            return
                                        state = getattr(self.app, "managed_ai_dialogs", None)
                                        if state is None or not state.is_active_pair(account, managed_sender):
                                            # Managed accounts never create an automatic loop unless a controlled
                                            # managed AI dialog pair was explicitly started by the dialog scheduler.
                                            return
                                        if not self._managed_ai_inside_work_window():
                                            self._finish_managed_ai_pair(account, managed_sender, "outside_work_window")
                                            return
                                        if not state.pair_can_continue(account, managed_sender):
                                            self._finish_managed_ai_pair(account, managed_sender, "daily_or_turn_limit")
                                            return
                                    if hasattr(self.app, "update_account_lifecycle"):
                                        self.app.update_account_lifecycle(account)
                                    if account.get("lifecycle_stage") != "ready":
                                        self._log_ai_error(
                                            account["session"],
                                            f"AI ожидает финальный этап аккаунта: {account.get('lifecycle_stage', 'unknown')}"
                                        )
                                        return

                                    async with self.ai_dialog_lock(account["session"], sender_id):
                                        async with self.global_operation_slot(
                                            cancel_check=lambda: not self._ai_responder_running
                                        ):
                                            try:
                                                async with self.session_lock(account["session"]):
                                                    sender = await event.get_sender()
                                                if sender and getattr(sender, "bot", False):
                                                    return
                                                if not await self._is_ai_sender_allowed(client, account, sender_id, sender):
                                                    self._log_ai_error(account["session"], "Входящий собеседник отсутствует в контактах Telegram")
                                                    return

                                                allowed, pause_reason = self.can_run_outbound(account)
                                                if not allowed:
                                                    self._log_ai_error(account["session"], f"Ответ остановлен: {pause_reason}")
                                                    return
                                                if self.app.config_data.get("test_mode", False) and not self.app.config_data.get(
                                                    "test_mode_generate_ai", False
                                                ):
                                                    self.app.log(
                                                        f"🧪 [{account['phone']}] Входящее разрешено, "
                                                        "но обращение к AI отключено в тестовом режиме."
                                                    )
                                                    return
                                                reserved_standard_reply = False
                                                if not managed_dialog:
                                                    if not self._reserve_ai_reply(account["session"], sender_id):
                                                        self._log_ai_error(account["session"], "Лимит ответов одному собеседнику достигнут")
                                                        return
                                                    reserved_standard_reply = True
                                                else:
                                                    state = getattr(self.app, "managed_ai_dialogs", None)
                                                    if state is None or not state.pair_can_continue(account, managed_sender):
                                                        self._finish_managed_ai_pair(account, managed_sender, "daily_or_turn_limit")
                                                        return

                                                history = self._get_ai_history(account["session"], sender_id)
                                                self.app.log(f"💬 Входящее на {account['phone']}. AI генерирует ответ...")
                                                reply_system_prompt = sys_prompt
                                                if managed_dialog:
                                                    reply_system_prompt = (
                                                        str(sys_prompt or "") + "\n" +
                                                        str(self.app.config_data.get("ai_managed_dialog_prompt", "") or "")
                                                    ).strip()
                                                reply, error_text = await self._generate_ai_with_typing(
                                                    client,
                                                    event.chat_id or sender_id,
                                                    incoming_text,
                                                    reply_system_prompt,
                                                    history=history,
                                                )
                                                if error_text:
                                                    if reserved_standard_reply:
                                                        self._release_ai_reply_reservation(account["session"], sender_id)
                                                    if managed_dialog:
                                                        self._finish_managed_ai_pair(account, managed_sender, error_text)
                                                    self._log_ai_error(account["session"], error_text)
                                                    return

                                                if self.app.config_data.get("test_mode", False):
                                                    self._append_ai_history(account["session"], sender_id, incoming_text, reply)
                                                    self.app.log(f"🧪 [{account['phone']}] AI-ответ создан, но не отправлен.")
                                                    if managed_dialog:
                                                        self._finish_managed_ai_pair(account, managed_sender, "test_preview")
                                                    if hasattr(self.app, "audit_event"):
                                                        self.app.audit_event("ai_reply_preview", account, {"sender_id": str(sender_id)})
                                                    return

                                                if not self._ai_typing_enabled():
                                                    delay_min = max(0, int(self.app.config_data.get("ai_reply_delay_min", 3)))
                                                    delay_max = max(0, int(self.app.config_data.get("ai_reply_delay_max", 7)))
                                                    delay_min, delay_max = sorted((delay_min, delay_max))
                                                    delay_left = random.uniform(delay_min, delay_max)
                                                    while delay_left > 0 and self._ai_responder_running:
                                                        step = min(0.5, delay_left)
                                                        await asyncio.sleep(step)
                                                        delay_left -= step
                                                if not self._ai_responder_running:
                                                    if reserved_standard_reply:
                                                        self._release_ai_reply_reservation(account["session"], sender_id)
                                                    if managed_dialog:
                                                        self._finish_managed_ai_pair(account, managed_sender, "responder_stopped")
                                                    return

                                                async with self.session_lock(account["session"]):
                                                    allowed, pause_reason = self.can_run_outbound(account)
                                                    if not allowed:
                                                        if reserved_standard_reply:
                                                            self._release_ai_reply_reservation(account["session"], sender_id)
                                                        if managed_dialog:
                                                            self._finish_managed_ai_pair(account, managed_sender, pause_reason or "outbound_paused")
                                                        return
                                                    await event.reply(reply)
                                                self._append_ai_history(account["session"], sender_id, incoming_text, reply)
                                                if managed_dialog:
                                                    state = getattr(self.app, "managed_ai_dialogs", None)
                                                    pair = state.record_pair_message(account, managed_sender) if state is not None else {}
                                                    if hasattr(self.app, "audit_event"):
                                                        self.app.audit_event(
                                                            "ai_managed_reply_sent", account,
                                                            {"peer": str(managed_sender.get("phone", "")), "turn": int(pair.get("turns", 0) or 0)},
                                                        )
                                                    self.app.log(
                                                        f"🧪 [{account['phone']}] AI↔AI ответ → [{managed_sender.get('phone')}] "
                                                        f"· {pair.get('turns', '?')}/{pair.get('max_turns', '?')}"
                                                    )
                                                    if (
                                                        int(pair.get("turns", 0) or 0) >= int(pair.get("max_turns", 0) or 0)
                                                        or not state.pair_can_continue(managed_sender, account)
                                                    ):
                                                        self._finish_managed_ai_pair(account, managed_sender, "turn_or_daily_limit")
                                                else:
                                                    if hasattr(self.app, "audit_event"):
                                                        self.app.audit_event("ai_reply_sent", account, {"sender_id": str(sender_id)})
                                                    self.app.log(f"✅ [{account['phone']}] AI отправил ответ")
                                            except ACCOUNT_STATUS_ERRORS as exc:
                                                if 'reserved_standard_reply' in locals() and reserved_standard_reply:
                                                    self._release_ai_reply_reservation(account["session"], sender_id)
                                                if managed_dialog:
                                                    self._finish_managed_ai_pair(account, managed_sender, f"account_error:{exc}")
                                                self.save_error_status(account, exc)
                                                self._log_ai_error(account["session"], str(exc))
                                                if isinstance(exc, SESSION_TERMINAL_ERRORS):
                                                    await self.release_account_client(account["session"])
                                            except Exception as exc:
                                                if 'reserved_standard_reply' in locals() and reserved_standard_reply:
                                                    self._release_ai_reply_reservation(account["session"], sender_id)
                                                if managed_dialog:
                                                    self._finish_managed_ai_pair(account, managed_sender, f"handler_error:{exc}")
                                                self._log_ai_error(account["session"], f"Ошибка обработчика AI: {exc}")

                                client.add_event_handler(handler, events.NewMessage(incoming=True))
                                self._ai_handlers[account["session"]] = (client, handler)
                                clients.append(client)
                                clients_by_session[str(account["session"])] = client
                                accounts_by_session[str(account["session"])] = account
                                self._ai_responder_sessions.add(str(account["session"]))
                    except Exception as e:
                        if isinstance(e, ACCOUNT_STATUS_ERRORS):
                            self.save_error_status(acc, e)
                        await self.release_account_client(acc["session"])
                        self.app.log(f"❌ Ошибка автоответчика {acc['phone']}: {e}")
                
                if not clients:
                    self.app.log("⚠️ AI-Автоответчик не активирован ни на одном аккаунте.")
                    return
                providers = ", ".join(self.ai_router.configured_providers()) or "не настроено"
                self.app.log(
                    f"🟢 AI-Автоответчик активирован на {len(clients)} аккаунтах; провайдеры: {providers}"
                )
                while self._ai_responder_running:
                    # Managed AI↔AI starts are executed only by the persistent
                    # AutopilotScheduler. The responder handles the replies after
                    # a scheduled pair has sent its first message.
                    await asyncio.sleep(1)
            finally:
                handlers = list(self._ai_handlers.items())
                self._ai_handlers.clear()
                self._ai_responder_sessions.clear()
                for session_name, (client, handler) in handlers:
                    try:
                        client.remove_event_handler(handler)
                        await self.release_account_client(session_name)
                    except Exception as exc:
                        self.app.log(f"⚠️ Ошибка остановки AI для {session_name}: {exc}")
                state = getattr(self.app, "managed_ai_dialogs", None)
                if state is not None:
                    state.finish_all_active("responder_stopped")
                self._ai_responder_running = False
                self.app.log("⏹ AI-Автоответчик остановлен.")

        self._ai_responder_future = bg_worker.submit(_task())
        if hasattr(self.app, "_track_background_future"):
            self.app._track_background_future("ai_responder", self._ai_responder_future)
        return True

    def stop_ai_responder(self, silent=False):
        if not self._ai_responder_running:
            if not silent:
                return self.app.messagebox.showinfo("Информация", "AI-Автоответчик уже остановлен.")
            return False
        self._ai_responder_running = False
        self.app.log("⏹ Запрошена остановка AI-Автоответчика...")
