import ctypes
import os
import shutil
import sys
import time
import uuid
import asyncio
import json
import re
import math
import random
import threading
import sqlite3
import hashlib
import errno
import socket
import subprocess
from copy import deepcopy
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog
from telethon import functions, types, errors as tg_errors
from PIL import Image, ImageTk, ImageDraw

try:
    import pystray
except ImportError:
    pystray = None

from config import (
    BASE_DIR, CONFIG_FILE, DATABASE_FILE, SESSIONS_DIR, AVATARS_DIR,
    TDATA_EXPORT_DIR,
    DIAGNOSTICS_DIR, QUARANTINE_DIR, BACKUPS_DIR, RESTORE_STAGE_DIR,
    COUNTRIES_MAP, THEMES, LOG_FILE, AUDIT_LOG_FILE,
    api_from_client_profile, assess_client_profile, client_profile_from_metadata,
    fingerprint_from_client_profile, generate_client_profile,
    load_and_merge_config, save_json,
    detect_country_by_phone, profile_pack_paths, get_profile_pack,
    normalize_profile_gender, PROFILE_GENDER_LABELS, PROFILE_IMAGE_SUFFIXES,
    append_audit_event, redact_audit_details, avatar_sets_for_profile,
    canonical_session_reference, country_session_folder,
    normalize_session_reference, session_artifact_paths,
    session_reference_from_file, UNSORTED_SESSION_FOLDER, CUSTOM_GEO_ERRORS,
    COUNTRY_CATALOG_ERRORS, country_catalog_labels,
    APP_LOCK_DEFAULT_PASSWORD, hash_app_lock_password, verify_app_lock_password,
)

from tam.adapters.storage import (
    ACCOUNT_FOLDERS, ACCOUNT_STATES, BackupManager, ProfessionalStore,
    apply_staged_restore, calculate_account_health, normalize_account_metadata,
    update_account_health
)

from integrations.telegram_contact_queue import ContactQueue, DeferredOperation
from integrations.managed_ai_dialogs import ManagedAIDialogState
from integrations.autopilot_scheduler import AutopilotScheduler
from integrations.session_guard import build_authorization_snapshot, compare_with_baseline
from integrations.group_join_queue import GroupJoinQueue, normalize_group_target
from integrations.account_spreadsheet_sync import AccountSpreadsheetSync
from integrations.runtime_state_snapshots import RuntimeStateSnapshotManager
from integrations.runtime_metrics import RuntimeMetricsStore
from integrations.notification_history import NotificationHistory, LEVELS as NOTIFICATION_LEVELS
from local_updater import (
    current_version as updater_current_version, ensure_update_dir,
    last_rollback_info, read_update_history, schedule_last_rollback,
)
from tam.domain.age import (
    day_number as real_day_number,
    elapsed_seconds as real_elapsed_seconds,
    format_elapsed as format_real_elapsed,
    format_remaining as format_real_remaining,
    full_days as real_full_days,
    parse_anchor_epoch,
    remaining_to_full_days,
    threshold_datetime as real_threshold_datetime,
)
from tam.domain.accounts import (
    contact_queue_account_id,
    normalise_contact_phone_target,
    scheduler_account_id,
)
from tam.domain.export import (
    exported_accounts_for_country,
    record_account_export_result,
    safe_export_folder_name,
    select_accounts_for_export,
)

from core import (
    TelegramAuthManager, bg_worker, trigger_ip_rotation, OPENTELE_AVAILABLE,
    ACCOUNT_STATUS_ERRORS, TWOFA_PASSWORD_ERRORS, format_proxy_string,
    parse_proxy_universal, test_proxy_route, probe_proxy_identity,
    country_matches_expected_geo, proxy_route_mode, render_proxy_route,
    render_proxy_rotation_url
)

if OPENTELE_AVAILABLE:
    from opentele.td import TDesktop
    from opentele.api import UseCurrentSession

_LOG_ROTATION_LOCK = threading.RLock()

# SQLite is authoritative; config.json is a compatibility mirror. Rewriting a
# multi-megabyte mirror on every single account touch is pure disk churn.
CONFIG_MIRROR_INTERVAL_SECONDS = 60.0


def config_mirror_is_due(last_written_at, now, force=False):
    """True when the compatibility config.json should be rewritten."""
    if force or CONFIG_MIRROR_INTERVAL_SECONDS <= 0 or not last_written_at:
        return True
    return (float(now) - float(last_written_at)) >= CONFIG_MIRROR_INTERVAL_SECONDS


def _rotate_log_file(path, max_bytes=10 * 1024 * 1024, backups=5):
    path = Path(path)
    # Hard safety invariant: generic runtime/log maintenance is never allowed
    # to rename/delete anything inside the live sessions directory.
    try:
        resolved_path = path.resolve(strict=False)
        resolved_sessions = Path(SESSIONS_DIR).resolve(strict=False)
        if resolved_path == resolved_sessions or resolved_sessions in resolved_path.parents:
            return False
    except Exception:
        # If the path cannot be proven safe, do not rotate it.
        return False
    try:
        limit = max(1, int(max_bytes))
        keep = max(1, int(backups))
    except (TypeError, ValueError):
        limit, keep = 10 * 1024 * 1024, 5
    with _LOG_ROTATION_LOCK:
        try:
            if not path.exists() or path.stat().st_size < limit:
                return False
            oldest = path.with_name(f"{path.name}.{keep}")
            if oldest.exists():
                oldest.unlink()
            for index in range(keep - 1, 0, -1):
                source = path.with_name(f"{path.name}.{index}")
                if source.exists():
                    source.replace(path.with_name(f"{path.name}.{index + 1}"))
            path.replace(path.with_name(f"{path.name}.1"))
            return True
        except OSError:
            return False


class LoggerWriter:
    def __init__(self, filename):
        self.filename = Path(filename)
        self._next_rotation_check = 0.0
    def write(self, message):
        if message.strip():
            try:
                now = time.monotonic()
                if now >= self._next_rotation_check:
                    _rotate_log_file(self.filename)
                    self._next_rotation_check = now + 60.0
                with _LOG_ROTATION_LOCK, open(self.filename, "a", encoding="utf-8") as f:
                    f.write(f"[SYSTEM] {message}\n")
            except OSError:
                pass
    def flush(self): pass

sys.stdout = LoggerWriter(LOG_FILE)
sys.stderr = LoggerWriter(LOG_FILE)

if sys.platform == "win32":
    try:
        ctypes.windll.kernel32.FreeConsole()
    except OSError:
        pass


APP_USER_MODEL_ID = "TelegramAccountManager.Desktop"


def _set_windows_app_user_model_id():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _enable_high_dpi_awareness():
    """Use a stable DPI mode so Tk stays smooth while moving between monitors."""
    if sys.platform != "win32":
        return

    # Tk may rebuild a large part of the widget tree for every WM_DPICHANGED
    # event in Per-Monitor-V2 mode. On a large interface this can make a window
    # visibly freeze while it crosses monitors with different Windows scaling.
    #
    # PROCESS_SYSTEM_DPI_AWARE keeps Tk at one stable scale. Windows can still
    # scale the finished window on the secondary display, while our own
    # monitor-fit code handles size/position against that monitor's work area.
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return
    except Exception:
        pass

    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _detect_windows_scale_percent(default=100):
    if sys.platform != "win32":
        return default
    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        dc = user32.GetDC(0)
        if not dc:
            return default
        try:
            dpi_x = gdi32.GetDeviceCaps(dc, 88)
        finally:
            user32.ReleaseDC(0, dc)
        if dpi_x:
            return max(100, int(round((dpi_x / 96.0) * 100)))
    except Exception:
        pass
    return default


_set_windows_app_user_model_id()
_enable_high_dpi_awareness()

class SingleInstanceGuard:
    def __init__(self, lock_path):
        self.lock_path = lock_path
        self.handle = None
        self.lock_file = None

    def acquire(self):
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            self.handle = kernel32.CreateMutexW(None, False, "Local\\TelegramScenarioAppFixed")
            if not self.handle or kernel32.GetLastError() == 183:
                if self.handle:
                    kernel32.CloseHandle(self.handle)
                    self.handle = None
                return False
            return True

        import fcntl
        self.lock_file = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self.lock_file.close()
            self.lock_file = None
            return False

    def release(self):
        if self.handle:
            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None
        if self.lock_file:
            try:
                import fcntl
                fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                self.lock_file.close()
                self.lock_file = None

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        try:
            self._native_tk_scaling = float(self.tk.call("tk", "scaling"))
        except (tk.TclError, TypeError, ValueError):
            self._native_tk_scaling = 4.0 / 3.0
        self._app_icon_photo = None
        self._ui_images = {}
        try:
            app_icon = BASE_DIR / "app.ico"
            if app_icon.exists():
                self.iconbitmap(default=str(app_icon))
                with Image.open(app_icon) as source_icon:
                    icon_image = source_icon.convert("RGBA")
                    self._app_icon_photo = ImageTk.PhotoImage(icon_image)
                    self.iconphoto(True, self._app_icon_photo)
        except (tk.TclError, OSError, ValueError):
            pass
        # Не показываем основной интерфейс до успешной проверки локального пароля.
        self.withdraw()
        try:
            apply_staged_restore(BASE_DIR, RESTORE_STAGE_DIR)
        except Exception as exc:
            self.withdraw()
            messagebox.showerror("Ошибка восстановления", str(exc))
            self.destroy()
            raise SystemExit(1)
        self._instance_guard = SingleInstanceGuard(LOG_FILE.with_name("app.lock"))
        if not self._instance_guard.acquire():
            self.withdraw()
            messagebox.showerror("Программа уже запущена", "Закройте второй экземпляр приложения и повторите.")
            self.destroy()
            raise SystemExit(1)
        self.title("Telegram Account Manager v15.85")
        self.geometry("1440x900")
        # Safe bootstrap minimum. The preferred minimum is applied later
        # only when the current monitor has enough usable space.
        self.minsize(720, 520)
        
        self._bind_copy_paste()
        self._install_mousewheel_router()

        self.messagebox = messagebox
        try:
            self.store = ProfessionalStore(DATABASE_FILE)
            self.config_data = self.store.bootstrap_config(load_and_merge_config())
            proxy_model_changed = False
            for proxy in self.config_data.get("proxies", []):
                mode = proxy_route_mode(proxy)
                if proxy.get("account_route_mode") != mode:
                    proxy["account_route_mode"] = mode
                    proxy_model_changed = True
                if "sticky_route_template" not in proxy:
                    proxy["sticky_route_template"] = ""
                    proxy_model_changed = True
                if "sticky_rotation_url_template" not in proxy:
                    proxy["sticky_rotation_url_template"] = ""
                    proxy_model_changed = True
                if mode == "exclusive":
                    try:
                        saved_max_accounts = int(proxy.get("max_accounts", 1) or 1)
                    except (TypeError, ValueError):
                        saved_max_accounts = 1
                    if saved_max_accounts != 1 or proxy.get("max_accounts") != 1:
                        proxy["max_accounts"] = 1
                        proxy_model_changed = True
            if proxy_model_changed:
                self.store.persist_config(self.config_data, create_snapshot=True)
            self.backup_manager = BackupManager(BACKUPS_DIR, self.store)
        except RuntimeError as exc:
            self.withdraw()
            messagebox.showerror("Не удалось открыть базу", str(exc))
            self._instance_guard.release()
            self.destroy()
            raise SystemExit(1)
        except Exception as exc:
            self.withdraw()
            messagebox.showerror("Не удалось открыть профессиональную базу", str(exc))
            self._instance_guard.release()
            self.destroy()
            raise SystemExit(1)
        self.current_theme_name = self._resolve_theme_name(self.config_data.get("theme", "⚡ Neon Pulse"))
        if self.config_data.get("theme") != self.current_theme_name:
            self.config_data["theme"] = self.current_theme_name
            try:
                self.store.persist_config(self.config_data, create_snapshot=False)
            except Exception:
                pass
        self.ui_font_size = max(10, int(self.config_data.get("ui_font_size", 11) or 11))
        self.ui_scale_percent = max(90, min(150, int(self.config_data.get("ui_scale_percent", _detect_windows_scale_percent()) or _detect_windows_scale_percent())))
        self.ui_open_maximized = bool(self.config_data.get("ui_open_maximized", True))
        self._configure_ui_scaling()

        if bool(self.config_data.get("app_lock_enabled", True)):
            if not self._startup_password_gate():
                try:
                    self.store.close()
                except Exception:
                    pass
                self._instance_guard.release()
                self.destroy()
                raise SystemExit(0)

        self.managed_ai_dialogs = ManagedAIDialogState(
            BASE_DIR / "ai-managed-dialogs.json",
            daily_min=int(self.config_data.get("ai_managed_daily_min", 30) or 30),
            daily_max=int(self.config_data.get("ai_managed_daily_max", 40) or 40),
        )
        self.auth = TelegramAuthManager(self)
        self.contact_queue = ContactQueue(
            BASE_DIR / "contact-queue.json",
            daily_min=int(self.config_data.get("contact_queue_daily_min", 1) or 1),
            daily_max=int(self.config_data.get("contact_queue_daily_max", 3) or 3),
            delay_min_seconds=float(self.config_data.get("contact_queue_delay_min_seconds", 1800)),
            delay_max_seconds=float(self.config_data.get("contact_queue_delay_max_seconds", 5400)),
            max_attempts=int(self.config_data.get("contact_queue_max_attempts", 2) or 2),
        )
        # v15.33: the queue is generated from active manager accounts as
        # mutual A↔B pairs. Legacy external target pools are retired during
        # the first synchronization and are not restored into config.json.
        self.config_data["contact_queue_mode"] = "mutual_managed"
        self.config_data["contact_queue_targets"] = []
        self.group_join_queue = GroupJoinQueue(
            BASE_DIR / "group-join-queue.json",
            daily_min=int(self.config_data.get("group_join_daily_min", 1)),
            daily_max=int(self.config_data.get("group_join_daily_max", 3)),
            delay_min_seconds=float(self.config_data.get("group_join_delay_min_seconds", 2700)),
            delay_max_seconds=float(self.config_data.get("group_join_delay_max_seconds", 7200)),
            max_attempts_per_day=int(self.config_data.get("group_join_max_attempts_per_day", 5)),
            max_accounts_per_group=int(self.config_data.get("group_join_max_accounts_per_group", 3)),
            global_delay_seconds=float(self.config_data.get("group_join_global_delay_seconds", 0)),
            already_pause_seconds=float(self.config_data.get("group_join_already_pause_seconds", 0)),
            request_pause_seconds=float(self.config_data.get("group_join_request_pause_seconds", 0)),
            error_pause_seconds=float(self.config_data.get("group_join_error_pause_seconds", 60)),
            approval_retry_seconds=float(self.config_data.get("group_join_approval_retry_seconds", 21600)),
            error_retry_seconds=float(self.config_data.get("group_join_error_retry_seconds", 1800)),
            floodwait_extra_seconds=float(self.config_data.get("group_join_floodwait_extra_seconds", 0)),
        )
        self.group_join_queue.replace_targets(self.config_data.get("group_join_targets", []))
        self._group_join_global_lock = None
        self._group_read_global_lock = None
        self.autopilot_scheduler = AutopilotScheduler(
            BASE_DIR / "autopilot-schedule.json",
            window_start=str(self.config_data.get("autopilot_window_start", "12:00") or "12:00"),
            window_end=str(self.config_data.get("autopilot_window_end", "20:00") or "20:00"),
            spread_bucket_seconds=float(self.config_data.get("autopilot_schedule_spread_seconds", 60) or 0),
        )
        self.account_sheet_sync = AccountSpreadsheetSync(BASE_DIR / "account-ledger.json")
        self.state_snapshot_manager = RuntimeStateSnapshotManager(BASE_DIR)
        self.runtime_metrics_store = RuntimeMetricsStore(
            BASE_DIR / "runtime-metrics.jsonl",
            max_lines=int(self.config_data.get("runtime_metrics_max_records", 20000) or 20000),
        )
        self.notification_history = NotificationHistory(BASE_DIR / "notifications.json", max_records=2000)
        self._contact_queue_running = False
        self._state_lock = threading.RLock()
        self._config_mirror_written_at = 0.0
        self._background_futures = {}
        self._closing = False
        self._tray_icon = None
        self._tray_thread = None
        self._tray_restore_state = "normal"
        self._tray_hidden_windows = []
        self._tray_notice_shown = False
        self._problem_center_window = None
        self._problem_center_tree = None
        self._problem_center_after_id = None
        self._problem_center_signature = None
        self._connectivity_after_id = None
        self._connectivity_check_running = False
        self._network_online = True
        self._network_last_change_at = time.time()
        self._network_last_error = ""
        self._maintenance_mode = bool(self.config_data.get("maintenance_mode", False))
        self._state_snapshot_after_id = None
        self._operation_metrics = deque(
            self.runtime_metrics_store.load_recent(hours=24, limit=5000),
            maxlen=5000,
        )
        self._performance_window = None
        self._performance_after_id = None
        self._notification_window = None
        self._notification_filter_var = None
        self._update_center_window = None
        self._graceful_update_running = False
        self._deep_diagnostics_running = False
        self._background_system_signature = ""
        self._safe_mode_running = False
        self._safe_mode_stop_requested = False
        self._safe_mode_started_ai = False
        self._safe_mode_future = None
        # Continuously refilled Autopilot worker pool.  These are asyncio Tasks
        # owned by the Autopilot loop, not per-cycle batches.
        self._autopilot_running_workers = {}
        self._autopilot_running_worker_meta = {}
        self._autopilot_account_activity = {}
        self._autopilot_session_cooldown_until = {}
        self._autopilot_dashboard = None
        self._autopilot_dashboard_after_id = None
        self._autopilot_dashboard_table_signature = None
        self._autopilot_dashboard_log_signature = None
        self._autopilot_startup_resume_after_id = None
        self._autopilot_startup_resume_attempts = 0
        self._contact_queue_sync_signature = None
        self._group_join_sync_signature = None
        self._settings_hub = None
        self._settings_hub_notebook = None
        self._settings_hub_ready = False
        self._settings_hub_build_after_id = None
        self._health_analytics_window = None
        self._health_analytics_refresh = None
        self._housekeeping_after_id = None
        self._account_sheet_sync_after_id = None
        self._account_sheet_live_after_id = None
        self._account_sheet_sync_running = False
        self._account_sheet_sync_pending = False
        self._account_sheet_last_success_at = ""
        self._account_sheet_last_error = ""
        self._account_sheet_window = None
        self._runtime_started_monotonic = time.monotonic()
        self._runtime_snapshot_cache = (0.0, None)
        self._cleanup_pause_active = False
        self._cleanup_resume_safe_mode = False
        self._cleanup_resume_ai = False
        self._maintenance_diagnostics_report = None
        self._export_pause_active = False
        self._export_resume_safe_mode = False
        self._export_resume_ai = False
        self._test_previewed_sessions = set()
        self._manual_login_running = False
        self._delete_account_running = False
        self._health_check_after_id = None
        self._backup_after_id = None
        self._storage_retention_after_id = None
        self._account_filter_after_id = None
        self._account_render_after_id = None
        self._account_render_generation = 0
        self._account_render_signature = None
        self._ui_log_buffer = []
        self._ui_log_flush_after_id = None
        self._ui_log_max_lines = 500
        self._account_page = max(
            0, int(self.config_data.get("ui_account_page", 0) or 0)
        )
        self._status_filter_selected = set(
            self.config_data.get("ui_status_filter", []) or []
        )
        self._country_filter_selected = set(
            self.config_data.get("ui_country_filter", []) or []
        )
        self._profile_filter_selected = set(
            self.config_data.get("ui_profile_filter", []) or []
        )
        self._action_filter_selected = set(
            self.config_data.get("ui_action_filter", []) or []
        )
        self._twofa_filter_selected = set(
            self.config_data.get("ui_twofa_filter", []) or []
        )
        self._account_filter_popup = None
        self._account_filter_popup_anchor = None
        self._sort_column = str(
            self.config_data.get("ui_account_sort_column", "created_at") or "created_at"
        )
        self._sort_reverse = bool(
            self.config_data.get("ui_account_sort_reverse", False)
        )
        self._ui_state_after_id = None
        self._ui_state_last_configure = 0.0
        self._ui_state_signature = None
        self._global_search_window = None
        self._global_search_after_id = None
        self._unified_search_popup = None
        self._unified_search_tree = None
        self._unified_search_after_id = None
        self._unified_search_payload = {}
        self._account_card_window = None
        self._cycle_error_counts = {"banned": 0, "spam": 0, "floodwait": 0, "proxy": 0}
        self._themed_panedwindows = []

        self._build_ui()
        self.apply_theme(self.current_theme_name)
        self._apply_initial_window_state()
        self._install_monitor_fit(self, min_width=1180, min_height=700)
        self.bind("<Configure>", self._schedule_ui_state_save, add="+")
        self._recover_interrupted_file_transactions()
        # Fill the table after the first frame; the data pass is synchronous and
        # the user should see the window before it runs.
        self.after(1, self.refresh_accounts)
        self.refresh_proxy_table()
        self.update_dashboard()
        self._update_maintenance_ui()
        self._refresh_problem_button()
        self._refresh_notification_badge()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._reschedule_health_check(initial=True)
        self._reschedule_backup(initial=True)
        self._reschedule_storage_retention(initial=True)
        self._reschedule_housekeeping(initial=True)
        # Ledger/quarantine history rewrites JSON files; let the window paint
        # first instead of delaying the first frame.
        self.after(1, self._deferred_startup_history_index)
        self._reschedule_account_sheet_sync(initial=True)
        self._reschedule_connectivity_watch(initial=True)
        self._reschedule_state_snapshot(initial=True)
        self.after(900, self._ensure_tray_icon)
        self.after(1400, self._repair_windows_autostart_if_needed)
        self.deiconify()
        self.lift()
        try:
            self.focus_force()
        except tk.TclError:
            pass
        self._schedule_autopilot_resume_after_startup()

    def _configure_ui_scaling(self):
        """Keep Windows/Tk native DPI and apply only the user's extra scale."""
        factor = max(0.9, min(1.5, float(self.ui_scale_percent) / 100.0))
        target = max(1.0, float(getattr(self, "_native_tk_scaling", 4.0 / 3.0)) * factor)
        try:
            self.tk.call("tk", "scaling", target)
        except tk.TclError:
            pass

    @staticmethod
    def _format_geometry(width, height, x, y):
        return f"{int(width)}x{int(height)}{int(x):+d}{int(y):+d}"

    def _monitor_workarea_for_point(self, x, y):
        """Return the usable work area of the nearest monitor."""
        if sys.platform == "win32":
            try:
                class POINT(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

                class RECT(ctypes.Structure):
                    _fields_ = [
                        ("left", ctypes.c_long),
                        ("top", ctypes.c_long),
                        ("right", ctypes.c_long),
                        ("bottom", ctypes.c_long),
                    ]

                class MONITORINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", ctypes.c_ulong),
                        ("rcMonitor", RECT),
                        ("rcWork", RECT),
                        ("dwFlags", ctypes.c_ulong),
                    ]

                user32 = ctypes.windll.user32
                user32.MonitorFromPoint.argtypes = [POINT, ctypes.c_uint]
                user32.MonitorFromPoint.restype = ctypes.c_void_p
                user32.GetMonitorInfoW.argtypes = [
                    ctypes.c_void_p,
                    ctypes.POINTER(MONITORINFO),
                ]
                user32.GetMonitorInfoW.restype = ctypes.c_bool

                monitor = user32.MonitorFromPoint(
                    POINT(int(x), int(y)),
                    2,
                )
                if monitor:
                    info = MONITORINFO()
                    info.cbSize = ctypes.sizeof(MONITORINFO)
                    if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                        work = info.rcWork
                        return (
                            int(work.left),
                            int(work.top),
                            int(work.right),
                            int(work.bottom),
                        )
            except Exception:
                pass

        try:
            left = int(self.winfo_vrootx())
            top = int(self.winfo_vrooty())
            width = int(self.winfo_vrootwidth())
            height = int(self.winfo_vrootheight())
            if width > 0 and height > 0:
                return (left, top, left + width, top + height)
        except tk.TclError:
            pass

        try:
            width = max(640, int(self.winfo_screenwidth()))
            height = max(480, int(self.winfo_screenheight()))
        except tk.TclError:
            width, height = 1280, 720
        return (0, 0, width, height)

    def _monitor_workarea_for_window(self, win=None, *, prefer_pointer=False):
        """Pick the monitor where a window currently lives."""
        if sys.platform == "win32" and prefer_pointer:
            try:
                class POINT(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                point = POINT()
                if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
                    return self._monitor_workarea_for_point(point.x, point.y)
            except Exception:
                pass

        widget = win or self
        try:
            width = max(1, int(widget.winfo_width()))
            height = max(1, int(widget.winfo_height()))
            x = int(widget.winfo_rootx()) + width // 2
            y = int(widget.winfo_rooty()) + height // 2

            if widget is not self and width <= 2 and height <= 2:
                root_width = max(1, int(self.winfo_width()))
                root_height = max(1, int(self.winfo_height()))
                x = int(self.winfo_rootx()) + root_width // 2
                y = int(self.winfo_rooty()) + root_height // 2

            return self._monitor_workarea_for_point(x, y)
        except tk.TclError:
            return self._monitor_workarea_for_point(0, 0)

    @staticmethod
    def _usable_monitor_rect(workarea, margin=12):
        left, top, right, bottom = map(int, workarea)
        margin = max(0, int(margin))
        if right - left > margin * 2 + 320:
            left += margin
            right -= margin
        if bottom - top > margin * 2 + 220:
            top += margin
            bottom -= margin
        return left, top, right, bottom

    def _set_adaptive_minsize(self, win, width, height):
        """Keep preferred minimums, but never larger than the current monitor."""
        try:
            width = max(320, int(width))
            height = max(220, int(height))
            win._adaptive_requested_min_width = width
            win._adaptive_requested_min_height = height

            left, top, right, bottom = self._usable_monitor_rect(
                self._monitor_workarea_for_window(win)
            )
            available_width = max(320, right - left)
            available_height = max(220, bottom - top)
            win.minsize(
                min(width, available_width),
                min(height, available_height),
            )
        except (tk.TclError, TypeError, ValueError):
            pass

    def _fit_window_to_current_monitor(self, win):
        """Shrink/reposition a window if it does not fit the monitor it was moved to."""
        try:
            if not win.winfo_exists():
                return
            state = str(win.state())
            if state in {"iconic", "withdrawn"}:
                return

            left, top, right, bottom = self._usable_monitor_rect(
                self._monitor_workarea_for_window(win)
            )
            available_width = max(320, right - left)
            available_height = max(220, bottom - top)

            requested_min_width = int(
                getattr(win, "_adaptive_requested_min_width", 320)
            )
            requested_min_height = int(
                getattr(win, "_adaptive_requested_min_height", 220)
            )
            win.minsize(
                min(requested_min_width, available_width),
                min(requested_min_height, available_height),
            )

            if state == "zoomed":
                return

            current_width = max(1, int(win.winfo_width()))
            current_height = max(1, int(win.winfo_height()))
            current_x = int(win.winfo_x())
            current_y = int(win.winfo_y())

            target_width = min(current_width, available_width)
            target_height = min(current_height, available_height)
            target_x = min(max(current_x, left), right - target_width)
            target_y = min(max(current_y, top), bottom - target_height)

            if (
                target_width != current_width
                or target_height != current_height
                or target_x != current_x
                or target_y != current_y
            ):
                win.geometry(
                    self._format_geometry(
                        target_width,
                        target_height,
                        target_x,
                        target_y,
                    )
                )
        except (tk.TclError, TypeError, ValueError):
            pass

    def _install_monitor_fit(self, win, *, min_width=320, min_height=220):
        """Fit after a move/resize without doing work for every Configure event."""
        self._set_adaptive_minsize(win, min_width, min_height)

        if getattr(win, "_adaptive_monitor_fit_installed", False):
            return
        win._adaptive_monitor_fit_installed = True
        win._adaptive_monitor_fit_after_id = None
        win._adaptive_monitor_last_configure = 0.0

        def schedule_fit(_event=None):
            try:
                if not win.winfo_exists():
                    return
                win._adaptive_monitor_last_configure = time.monotonic()

                # Important: do not cancel/recreate an `after` callback for every
                # mouse-move pixel. One lightweight timer follows the drag.
                if getattr(win, "_adaptive_monitor_fit_after_id", None) is None:
                    win._adaptive_monitor_fit_after_id = win.after(
                        260,
                        lambda: self._run_monitor_fit(win),
                    )
            except tk.TclError:
                pass

        def cleanup(event):
            if event.widget is not win:
                return
            pending = getattr(win, "_adaptive_monitor_fit_after_id", None)
            if pending is not None:
                try:
                    win.after_cancel(pending)
                except tk.TclError:
                    pass
            win._adaptive_monitor_fit_after_id = None

        win.bind("<Configure>", schedule_fit, add="+")
        win.bind("<Map>", schedule_fit, add="+")
        win.bind("<Destroy>", cleanup, add="+")

    def _run_monitor_fit(self, win):
        try:
            if not win.winfo_exists():
                return

            last_configure = float(
                getattr(win, "_adaptive_monitor_last_configure", 0.0) or 0.0
            )
            quiet_for = time.monotonic() - last_configure

            # The window is still being moved/resized. Keep the same logical
            # timer alive and check again later instead of touching geometry.
            if quiet_for < 0.24:
                remaining_ms = max(40, int((0.24 - quiet_for) * 1000))
                win._adaptive_monitor_fit_after_id = win.after(
                    remaining_ms,
                    lambda: self._run_monitor_fit(win),
                )
                return

            win._adaptive_monitor_fit_after_id = None
            self._fit_window_to_current_monitor(win)
        except (tk.TclError, TypeError, ValueError):
            try:
                win._adaptive_monitor_fit_after_id = None
            except Exception:
                pass

    def _schedule_ui_state_save(self, _event=None):
        if self._closing:
            return

        self._ui_state_last_configure = time.monotonic()
        if self._ui_state_after_id is None:
            self._ui_state_after_id = self.after(
                850,
                self._run_deferred_ui_state_save,
            )

    def _run_deferred_ui_state_save(self):
        if self._closing:
            self._ui_state_after_id = None
            return

        last_configure = float(
            getattr(self, "_ui_state_last_configure", 0.0) or 0.0
        )
        quiet_for = time.monotonic() - last_configure
        if quiet_for < 0.75:
            remaining_ms = max(80, int((0.75 - quiet_for) * 1000))
            self._ui_state_after_id = self.after(
                remaining_ms,
                self._run_deferred_ui_state_save,
            )
            return

        self._ui_state_after_id = None
        self._save_ui_state()

    def _save_ui_state(self):
        self._ui_state_after_id = None
        if self._closing:
            return

        try:
            state = str(self.state())
        except tk.TclError:
            state = "normal"

        try:
            geometry = str(self.geometry()) if state != "iconic" else ""
        except tk.TclError:
            geometry = ""

        payload = {
            "ui_last_geometry": geometry,
            "ui_last_window_state": state,
            "ui_account_search": (
                self.search_var.get().strip()
                if hasattr(self, "search_var")
                else ""
            ),
            "ui_account_page": int(self._account_page),
            "ui_status_filter": sorted(self._status_filter_selected),
            "ui_country_filter": sorted(self._country_filter_selected),
            "ui_profile_filter": sorted(self._profile_filter_selected),
            "ui_action_filter": sorted(self._action_filter_selected),
            "ui_twofa_filter": sorted(self._twofa_filter_selected),
            "ui_account_sort_column": str(self._sort_column),
            "ui_account_sort_reverse": bool(self._sort_reverse),
            "account_page_size": (
                self.page_size_var.get()
                if hasattr(self, "page_size_var")
                else self.config_data.get("account_page_size", 100)
            ),
        }
        signature = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if signature == self._ui_state_signature:
            return
        self._ui_state_signature = signature
        self.config_data.update(payload)
        # Only UI keys changed. Rewriting every account row and proxy for a
        # window resize is pure disk churn on the UI thread; the settings live
        # in config.json, the entities in SQLite are untouched.
        self._write_config_mirror(force=True)

    def _apply_initial_window_state(self):
        self._configure_ui_scaling()
        self.update_idletasks()

        saved_geometry = str(
            self.config_data.get("ui_last_geometry", "") or ""
        ).strip()

        # If the user asked for maximized startup, do not let an old small
        # saved geometry override that preference.
        if self.ui_open_maximized and sys.platform == "win32":
            try:
                if saved_geometry:
                    self.geometry(saved_geometry)
                    self.update_idletasks()
                    self._fit_window_to_current_monitor(self)
                else:
                    left, top, right, bottom = self._usable_monitor_rect(
                        self._monitor_workarea_for_window(
                            self, prefer_pointer=True
                        )
                    )
                    self.geometry(
                        self._format_geometry(
                            min(1360, right - left),
                            min(820, bottom - top),
                            left + 20,
                            top + 20,
                        )
                    )
                self.update_idletasks()
                self.state("zoomed")
                return
            except tk.TclError:
                pass

        if saved_geometry:
            try:
                self.geometry(saved_geometry)
                self.update_idletasks()
                self._fit_window_to_current_monitor(self)
            except tk.TclError:
                saved_geometry = ""

        if not saved_geometry:
            left, top, right, bottom = self._usable_monitor_rect(
                self._monitor_workarea_for_window(
                    self, prefer_pointer=True
                )
            )
            work_width = max(640, right - left)
            work_height = max(480, bottom - top)
            width = min(max(1280, int(work_width * 0.92)), 1680, work_width)
            height = min(max(760, int(work_height * 0.90)), 1040, work_height)
            x = left + max(0, (work_width - width) // 2)
            y = top + max(0, (work_height - height) // 2)
            try:
                self.geometry(self._format_geometry(width, height, x, y))
                self.update_idletasks()
            except tk.TclError:
                return

        # Windowed mode still needs enough room for the account actions and the
        # right control panel.  Old tiny geometries are enlarged automatically.
        try:
            left, top, right, bottom = self._usable_monitor_rect(
                self._monitor_workarea_for_window(self)
            )
            work_width = max(640, right - left)
            work_height = max(480, bottom - top)
            preferred_width = min(1320, work_width)
            preferred_height = min(780, work_height)
            current_width = max(1, int(self.winfo_width()))
            current_height = max(1, int(self.winfo_height()))
            target_width = min(work_width, max(current_width, preferred_width))
            target_height = min(work_height, max(current_height, preferred_height))
            x = min(max(int(self.winfo_x()), left), right - target_width)
            y = min(max(int(self.winfo_y()), top), bottom - target_height)
            self.geometry(
                self._format_geometry(
                    target_width, target_height, x, y
                )
            )
            self._fit_window_to_current_monitor(self)
        except (tk.TclError, TypeError, ValueError):
            pass

    def _size_dialog(
        self,
        win,
        *,
        width_ratio=0.82,
        height_ratio=0.84,
        max_width=1280,
        max_height=980,
        min_width=780,
        min_height=620,
    ):
        """Size a dialog against the usable area of the main window's monitor."""
        left, top, right, bottom = self._usable_monitor_rect(
            self._monitor_workarea_for_window(self)
        )
        work_width = max(320, right - left)
        work_height = max(220, bottom - top)

        actual_min_width = min(max(320, int(min_width)), work_width)
        actual_min_height = min(max(220, int(min_height)), work_height)

        width = min(
            int(max_width),
            max(actual_min_width, int(work_width * float(width_ratio))),
            work_width,
        )
        height = min(
            int(max_height),
            max(actual_min_height, int(work_height * float(height_ratio))),
            work_height,
        )

        x = left + max(0, (work_width - width) // 2)
        y = top + max(0, (work_height - height) // 2)

        try:
            win.geometry(self._format_geometry(width, height, x, y))
        except tk.TclError:
            pass

        self._set_adaptive_minsize(win, min_width, min_height)
        self._install_monitor_fit(
            win,
            min_width=min_width,
            min_height=min_height,
        )

    def _create_adaptive_scroll_body(self, parent, *, padding=0):
        """Scrollable body whose scrollbar is visible only when content does not fit."""
        colors = self._theme_colors()
        holder = ttk.Frame(parent)
        canvas = tk.Canvas(holder, highlightthickness=0, borderwidth=0, bg=colors["bg"])
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas, padding=padding)
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        state = {"scrolling": False, "after_id": None}

        def refresh_scroll():
            state["after_id"] = None
            try:
                needed = inner.winfo_reqheight() > canvas.winfo_height() + 2
                canvas.configure(scrollregion=canvas.bbox("all"))
                if needed and not state["scrolling"]:
                    scrollbar.pack(side="right", fill="y")
                    state["scrolling"] = True
                elif not needed and state["scrolling"]:
                    scrollbar.pack_forget()
                    canvas.yview_moveto(0)
                    state["scrolling"] = False
            except tk.TclError:
                pass

        def schedule_refresh(_event=None):
            try:
                pending = state.get("after_id")
                if pending:
                    canvas.after_cancel(pending)
                state["after_id"] = canvas.after(24, refresh_scroll)
            except tk.TclError:
                pass

        def on_canvas_configure(event):
            try:
                canvas.itemconfigure(window_id, width=event.width)
            except tk.TclError:
                pass
            schedule_refresh()

        inner.bind("<Configure>", schedule_refresh)
        canvas.bind("<Configure>", on_canvas_configure)
        self._register_mousewheel_target(holder, canvas)
        self._register_mousewheel_target(inner, canvas)
        self._register_mousewheel_target(canvas)
        holder.after_idle(schedule_refresh)
        return holder, inner

    def _ui_perf_end(self, name, started, details=""):
        try:
            elapsed_ms = (time.perf_counter() - float(started)) * 1000.0
            threshold = max(0.0, float(self.config_data.get("ui_perf_log_threshold_ms", 100) or 0))
        except (TypeError, ValueError):
            elapsed_ms, threshold = 0.0, 100.0
        if elapsed_ms >= threshold:
            suffix = f" · {details}" if details else ""
            print(f"[UI PERF] {name}: {elapsed_ms:.1f} ms{suffix}")
        return elapsed_ms

    @staticmethod
    def _process_memory_mb():
        if sys.platform != "win32":
            return 0.0
        try:
            class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t),
                ]
            counters = PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(counters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return float(counters.WorkingSetSize) / (1024.0 * 1024.0)
        except Exception:
            pass
        return 0.0

    @staticmethod
    def _format_uptime(seconds):
        seconds = max(0, int(seconds or 0))
        days, seconds = divmod(seconds, 86400)
        hours, seconds = divmod(seconds, 3600)
        minutes, _ = divmod(seconds, 60)
        if days:
            return f"{days}д {hours}ч {minutes}м"
        if hours:
            return f"{hours}ч {minutes}м"
        return f"{minutes}м"

    def _runtime_snapshot(self, force=False):
        now = time.monotonic()
        cached_at, cached = getattr(self, "_runtime_snapshot_cache", (0.0, None))
        if not force and cached and now - float(cached_at or 0.0) < 5.0:
            return cached
        with self._state_lock:
            futures = [f for f in self._background_futures.values() if f and not f.done()]
        clients = list(getattr(self.auth, "_clients", {}).values())
        connected = sum(1 for client in clients if client is not None and client.is_connected())
        try:
            after_callbacks = len(self.tk.call("after", "info"))
        except Exception:
            after_callbacks = 0
        snapshot = {
            "uptime": now - self._runtime_started_monotonic,
            "ram_mb": self._process_memory_mb(),
            "futures": len(futures),
            "clients": len(clients),
            "connected": connected,
            "after_callbacks": after_callbacks,
        }
        self._runtime_snapshot_cache = (now, snapshot)
        return snapshot

    def _runtime_snapshot_text(self):
        snapshot = self._runtime_snapshot()
        load = self._load_stats_snapshot()
        return (
            f"⏱ {self._format_uptime(snapshot['uptime'])} · "
            f"RAM {snapshot['ram_mb']:.0f} MB · "
            f"задач {snapshot['futures']} · "
            f"клиентов {snapshot['connected']}/{snapshot['clients']} · "
            f"операций/час {load['operations_hour']} · "
            f"среднее {load['average_seconds']:.1f}с · "
            f"ошибок/час {load['errors_hour']}"
        )

    def _startup_password_gate(self):
        """Block application startup until the local app-lock password is verified."""
        result = {"ok": False}
        colors = THEMES.get(
            self.current_theme_name, THEMES["🌙 Тёмная (Dark Slate)"]
        )
        win = self._create_toplevel()
        win.title("🔐 Вход в Telegram Account Manager")
        win.resizable(False, False)
        win.configure(background=colors["bg"])
        # IMPORTANT: do not make the startup dialog transient to the withdrawn
        # root window. On Windows a transient child of a hidden owner can stay
        # invisible even though the Python process is running. Keep this login
        # window independent until authentication succeeds.

        frame = tk.Frame(win, bg=colors["bg"], padx=24, pady=22)
        frame.pack(fill="both", expand=True)
        tk.Label(
            frame, text="Telegram Account Manager", font=("Segoe UI", 16, "bold"),
            bg=colors["bg"], fg=colors["fg"],
        ).pack(anchor="w")
        tk.Label(
            frame, text="Введите пароль программы, чтобы открыть основное окно.",
            font=("Segoe UI", 10), bg=colors["bg"], fg=colors["fg"],
        ).pack(anchor="w", pady=(5, 14))

        password_var = tk.StringVar()
        show_var = tk.BooleanVar(value=False)
        status_var = tk.StringVar(value="")
        entry = tk.Entry(
            frame, textvariable=password_var, show="*", font=("Segoe UI", 12),
            bg=colors["entry_bg"], fg=colors["entry_fg"], insertbackground=colors["entry_fg"],
            relief="flat", width=34,
        )
        entry.pack(fill="x", ipady=7)

        def toggle_password():
            entry.configure(show="" if show_var.get() else "*")

        tk.Checkbutton(
            frame, text="Показать пароль", variable=show_var, command=toggle_password,
            bg=colors["bg"], fg=colors["fg"], activebackground=colors["bg"],
            activeforeground=colors["fg"], selectcolor=colors["card_bg"],
        ).pack(anchor="w", pady=(8, 2))
        tk.Label(
            frame, textvariable=status_var, font=("Segoe UI", 9),
            bg=colors["bg"], fg="#f38ba8",
        ).pack(anchor="w", pady=(2, 8))

        buttons = tk.Frame(frame, bg=colors["bg"])
        buttons.pack(fill="x", pady=(4, 0))

        def submit(_event=None):
            if verify_app_lock_password(
                password_var.get(),
                self.config_data.get("app_lock_password_salt", ""),
                self.config_data.get("app_lock_password_hash", ""),
            ):
                # Do not destroy the modal window directly from a <Return>
                # callback. On Windows/Tk the key event can continue after the
                # widget is destroyed while the withdrawn root is still being
                # initialized, which may leave the application invisible.
                result["ok"] = True
                try:
                    win.grab_release()
                except tk.TclError:
                    pass
                try:
                    entry.configure(state="disabled")
                except tk.TclError:
                    pass
                try:
                    win.withdraw()
                except tk.TclError:
                    pass
                win.after_idle(win.destroy)
                return "break"
            status_var.set("Неверный пароль.")
            password_var.set("")
            entry.focus_set()
            return "break"

        def cancel():
            result["ok"] = False
            win.destroy()

        tk.Button(
            buttons, text="Отмена", command=cancel, padx=14, pady=7,
            bg=colors["card_bg"], fg=colors["fg"], activebackground=colors["entry_bg"],
            activeforeground=colors["fg"], relief="flat",
        ).pack(side="right")
        tk.Button(
            buttons, text="Войти", command=submit, padx=18, pady=7,
            bg=colors["accent"], fg=colors["accent_text"], activebackground=colors["accent"],
            activeforeground=colors["accent_text"], relief="flat",
        ).pack(side="right", padx=(0, 8))

        entry.bind("<Return>", submit)
        entry.bind("<KP_Enter>", submit)
        win.protocol("WM_DELETE_WINDOW", cancel)
        win.update_idletasks()
        width = max(430, win.winfo_reqwidth())
        height = max(245, win.winfo_reqheight())
        x = max(0, (win.winfo_screenwidth() - width) // 2)
        y = max(0, (win.winfo_screenheight() - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")
        # Explicitly map and raise the login window. This is especially important
        # on Windows where the main Tk window is deliberately withdrawn here.
        win.deiconify()
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        win.lift()
        win.grab_set()
        try:
            win.wait_visibility()
        except tk.TclError:
            pass
        entry.focus_force()

        def _drop_topmost():
            try:
                if win.winfo_exists():
                    win.attributes("-topmost", False)
            except tk.TclError:
                pass

        win.after(700, _drop_topmost)
        self.wait_window(win)
        return bool(result["ok"])

    def _bind_copy_paste(self):
        for k in ["<Control-c>", "<Control-C>"]: self.bind_all(k, lambda e: self._text_action(e, "<<Copy>>"))
        for k in ["<Control-v>", "<Control-V>"]: self.bind_all(k, lambda e: self._text_action(e, "<<Paste>>"))
        for k in ["<Control-x>", "<Control-X>"]: self.bind_all(k, lambda e: self._text_action(e, "<<Cut>>"))
        for k in ["<Control-a>", "<Control-A>"]: self.bind_all(k, lambda e: self._text_action(e, "<<SelectAll>>"))

    def _text_action(self, event, action):
        w = self.focus_get()
        if isinstance(w, (tk.Entry, ttk.Entry, tk.Text)):
            try: 
                w.event_generate(action)
                return "break"
            except tk.TclError:
                pass

    def _create_toplevel(self):
        """Create a native window whose uncovered areas follow the active theme."""
        colors = THEMES.get(
            self.current_theme_name, THEMES["🌙 Тёмная (Dark Slate)"]
        )
        win = tk.Toplevel(self, background=colors["bg"])
        self._install_monitor_fit(win, min_width=320, min_height=220)
        try:
            app_icon = BASE_DIR / "app.ico"
            if app_icon.exists():
                win.iconbitmap(default=str(app_icon))
            if self._app_icon_photo is not None:
                win.iconphoto(False, self._app_icon_photo)
        except tk.TclError:
            pass
        return win

    def _make_toolbar_monitor_icon(self, size=20):
        """Create a crisp monitor glyph as a real image instead of an emoji glyph."""
        cache_key = f"monitor-{size}"
        cached = self._ui_images.get(cache_key)
        if cached is not None:
            return cached
        scale = 4
        canvas_size = size * scale
        image = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        stroke = max(3, scale * 2)
        margin = int(canvas_size * 0.12)
        screen_bottom = int(canvas_size * 0.68)
        draw.rounded_rectangle(
            (margin, margin, canvas_size - margin, screen_bottom),
            radius=int(canvas_size * 0.08), outline=(255, 255, 255, 255), width=stroke
        )
        center_x = canvas_size // 2
        draw.line((center_x, screen_bottom, center_x, int(canvas_size * 0.82)), fill=(255,255,255,255), width=stroke)
        draw.line((int(canvas_size*0.32), int(canvas_size*0.84), int(canvas_size*0.68), int(canvas_size*0.84)), fill=(255,255,255,255), width=stroke)
        image = image.resize((size, size), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(image)
        self._ui_images[cache_key] = photo
        return photo

    def _create_themed_text(self, parent, *, log=False, **kwargs):
        """Create a multiline input without the white native-Tk flash/background."""
        colors = THEMES.get(
            self.current_theme_name, THEMES["🌙 Тёмная (Dark Slate)"]
        )
        background = colors["log_bg"] if log else colors["entry_bg"]
        foreground = colors["log_fg"] if log else colors["entry_fg"]
        options = {
            "background": background,
            "foreground": foreground,
            "insertbackground": foreground,
            "selectbackground": colors["tree_sel"],
            "selectforeground": colors["entry_fg"],
            "highlightbackground": colors["border"],
            "highlightcolor": colors["accent"],
            "highlightthickness": 1,
            "borderwidth": 0,
            "relief": "flat",
            "font": ("Segoe UI", self.ui_font_size),
            "padx": 10,
            "pady": 8,
        }
        options.update(kwargs)
        widget = tk.Text(parent, **options)
        widget._theme_log_widget = bool(log)
        return widget

    def _install_mousewheel_router(self):
        """Route the wheel to marked tables and scrollable panels under the pointer."""
        self.bind_all("<MouseWheel>", self._route_mousewheel, add="+")
        self.bind_all("<Button-4>", self._route_mousewheel, add="+")
        self.bind_all("<Button-5>", self._route_mousewheel, add="+")

    @staticmethod
    def _register_mousewheel_target(area, target=None):
        area._mousewheel_target = target or area

    def _route_mousewheel(self, event):
        try:
            widget = self.winfo_containing(event.x_root, event.y_root) or event.widget
        except (AttributeError, tk.TclError):
            widget = event.widget

        target = None
        current = widget
        while current is not None:
            target = getattr(current, "_mousewheel_target", None)
            if target is not None:
                break
            current = getattr(current, "master", None)
        if target is None:
            return None
        # Settings tabs use adaptive scrolling. If all content fits in the
        # viewport, let the wheel behave normally instead of scrolling an
        # empty canvas / consuming the event.
        if getattr(target, "_mousewheel_enabled", True) is False:
            return None

        if getattr(event, "num", None) == 4:
            units = -2
        elif getattr(event, "num", None) == 5:
            units = 2
        else:
            delta = int(getattr(event, "delta", 0) or 0)
            if not delta:
                return None
            steps = max(1, abs(delta) // 120)
            units = (-2 if delta > 0 else 2) * steps
        try:
            target.yview_scroll(units, "units")
            return "break"
        except tk.TclError:
            return None

    def _open_prerequisite_window(
        self,
        title,
        heading,
        message,
        disabled_action_text,
        resolve_text="",
        resolve_command=None,
    ):
        """Open a real themed window for an action whose prerequisites are not ready yet."""
        win = self._create_toplevel()
        win.title(title)
        self._size_dialog(win, width_ratio=0.46, height_ratio=0.40, max_width=760, max_height=440, min_width=620, min_height=330)
        self._set_adaptive_minsize(win, 520, 260)
        win.transient(self)
        win.focus_set()
        win.grab_set()

        root = ttk.Frame(win, padding=18)
        root.pack(fill="both", expand=True)
        ttk.Label(root, text=heading, style="Title.TLabel").pack(anchor="w")
        ttk.Label(root, text=message, wraplength=540).pack(
            anchor="w", fill="x", pady=(6, 12)
        )

        state_box = ttk.LabelFrame(root, text="Что нужно сделать", padding=12)
        state_box.pack(fill="both", expand=True)
        ttk.Label(
            state_box,
            text=(
                "Подготовьте или выберите данные в основной таблице. Окно можно открыть "
                "снова сразу после этого; пустая операция не будет запущена."
            ),
            wraplength=510,
        ).pack(anchor="w")

        buttons = ttk.Frame(root)
        buttons.pack(fill="x", pady=(14, 0))
        ttk.Button(buttons, text="Закрыть", command=win.destroy).pack(side="right")
        if resolve_text and resolve_command is not None:
            def resolve():
                win.destroy()
                self.after_idle(resolve_command)

            ttk.Button(buttons, text=resolve_text, command=resolve).pack(
                side="right", padx=(0, 8)
            )
        ttk.Button(
            buttons,
            text=disabled_action_text,
            style="Accent.TButton",
            state="disabled",
        ).pack(side="left")
        return win

    def _open_account_selection_prerequisite(
        self, title, heading, message, disabled_action_text
    ):
        accounts_exist = bool(self.config_data.get("accounts", []))
        return self._open_prerequisite_window(
            title=title,
            heading=heading,
            message=message,
            disabled_action_text=disabled_action_text,
            resolve_text="Перейти к таблице" if accounts_exist else "Добавить / импортировать",
            resolve_command=self.accounts_tree.focus_set if accounts_exist else self.open_manual_add,
        )

    @staticmethod
    def _resolve_theme_name(theme_name):
        if theme_name in THEMES:
            return theme_name
        if "⚡ Neon Pulse" in THEMES:
            return "⚡ Neon Pulse"
        if "🌙 Тёмная (Dark Slate)" in THEMES:
            return "🌙 Тёмная (Dark Slate)"
        try:
            return next(iter(THEMES))
        except StopIteration:
            raise RuntimeError("В приложении не осталось ни одной доступной темы интерфейса.")

    def _theme_colors(self):
        resolved = self._resolve_theme_name(getattr(self, "current_theme_name", ""))
        if resolved != getattr(self, "current_theme_name", None):
            self.current_theme_name = resolved
        return THEMES[resolved]

    def apply_theme(self, theme_name):
        theme_name = self._resolve_theme_name(theme_name)
        self.current_theme_name = theme_name
        c = THEMES[theme_name]
        self.ui_font_size = max(10, int(self.config_data.get("ui_font_size", getattr(self, "ui_font_size", 11)) or 11))
        self.ui_scale_percent = max(90, min(150, int(self.config_data.get("ui_scale_percent", getattr(self, "ui_scale_percent", 100)) or getattr(self, "ui_scale_percent", 100))))
        self._configure_ui_scaling()
        base = self.ui_font_size
        self.configure(bg=c["bg"])
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=c["bg"], foreground=c["fg"], font=("Segoe UI", base))
        style.configure("TFrame", background=c["bg"])
        style.configure("Card.TFrame", background=c["card_bg"], relief="flat", borderwidth=0)
        style.configure("Panel.TFrame", background=c["card_bg"], relief="flat", borderwidth=1)
        style.configure("Toolbar.TFrame", background=c["bg"], relief="flat")
        style.configure("StatusCard.TFrame", background=c["card_bg"], relief="flat", borderwidth=0)
        style.configure("TLabel", background=c["bg"], foreground=c["fg"], font=("Segoe UI", base))
        style.configure("Card.TLabel", background=c["card_bg"], foreground=c["fg"], font=("Segoe UI", base))
        style.configure("StatusCard.TLabel", background=c["card_bg"], foreground=c["fg"], font=("Segoe UI Semibold", base, "bold"))
        style.configure("Title.TLabel", font=("Segoe UI Semibold", base + 10, "bold"), foreground=c["fg"])
        style.configure("Subtitle.TLabel", font=("Segoe UI", max(9, base - 1)), foreground=c.get("muted", c["accent"]))
        style.configure("Section.TLabel", font=("Segoe UI Semibold", base + 1, "bold"), foreground=c["accent"])
        style.configure("TLabelframe", background=c["bg"], borderwidth=1, relief="solid")
        style.configure("TLabelframe.Label", background=c["bg"], foreground=c["fg"], font=("Segoe UI Semibold", base + 1, "bold"))
        style.configure("TCheckbutton", background=c["bg"], foreground=c["fg"], font=("Segoe UI", base))
        style.map("TCheckbutton", background=[("active", c["bg"])])
        style.configure("TRadiobutton", background=c["bg"], foreground=c["fg"], font=("Segoe UI", base))
        style.map("TRadiobutton", background=[("active", c["bg"])])
        
        style.configure(
            "TButton", background=c["card_bg"], foreground=c["fg"],
            font=("Segoe UI Semibold", base), padding=(14, 10), borderwidth=1,
            relief="flat", anchor="center", focuscolor=c["card_bg"], focusthickness=0,
            bordercolor=c["border"], lightcolor=c["card_bg"], darkcolor=c["card_bg"]
        )
        style.map(
            "TButton",
            background=[("active", c["entry_bg"]), ("pressed", c["tree_sel"])],
            foreground=[("active", c["fg"]), ("pressed", c["fg"])],
            relief=[("pressed", "flat"), ("active", "flat"), ("!disabled", "flat")],
            bordercolor=[("active", c["accent"]), ("pressed", c["accent"])],
            lightcolor=[("active", c["entry_bg"]), ("pressed", c["tree_sel"])],
            darkcolor=[("active", c["entry_bg"]), ("pressed", c["tree_sel"])],
        )
        style.configure(
            "Accent.TButton", background=c["accent"], foreground=c["accent_text"],
            font=("Segoe UI Semibold", base, "bold"), padding=(16, 11), borderwidth=0,
            relief="flat", anchor="center", focuscolor=c["accent"], focusthickness=0,
            bordercolor=c["accent"], lightcolor=c["accent"], darkcolor=c["accent"]
        )
        style.map(
            "Accent.TButton",
            background=[("active", c["accent"]), ("pressed", c["accent"])],
            foreground=[("active", c["accent_text"]), ("pressed", c["accent_text"])],
            relief=[("pressed", "flat"), ("active", "flat")],
            bordercolor=[("active", c["accent"]), ("pressed", c["accent"])],
            lightcolor=[("active", c["accent"]), ("pressed", c["accent"])],
            darkcolor=[("active", c["accent"]), ("pressed", c["accent"])],
        )
        accent2 = c.get("accent2", "#9b7cff")
        success = c.get("success", "#54d89a")
        style.configure(
            "Secondary.TButton", background=accent2, foreground="#ffffff",
            font=("Segoe UI Semibold", base, "bold"), padding=(16, 11), borderwidth=0,
            relief="flat", anchor="center", focuscolor=accent2, focusthickness=0,
            bordercolor=accent2, lightcolor=accent2, darkcolor=accent2
        )
        style.map(
            "Secondary.TButton",
            background=[("active", accent2), ("pressed", accent2)],
            foreground=[("active", "#ffffff"), ("pressed", "#ffffff")],
            relief=[("pressed", "flat"), ("active", "flat")],
            bordercolor=[("active", accent2), ("pressed", accent2)],
            lightcolor=[("active", accent2), ("pressed", accent2)],
            darkcolor=[("active", accent2), ("pressed", accent2)],
        )
        style.configure(
            "Success.TButton", background=success, foreground="#08151a",
            font=("Segoe UI Semibold", base, "bold"), padding=(16, 11), borderwidth=0,
            relief="flat", anchor="center", focuscolor=success, focusthickness=0,
            bordercolor=success, lightcolor=success, darkcolor=success
        )
        style.map(
            "Success.TButton",
            background=[("active", success), ("pressed", success)],
            foreground=[("active", "#08151a"), ("pressed", "#08151a")],
            relief=[("pressed", "flat"), ("active", "flat")],
            bordercolor=[("active", success), ("pressed", success)],
            lightcolor=[("active", success), ("pressed", success)],
            darkcolor=[("active", success), ("pressed", success)],
        )
        
        style.configure("TCombobox", fieldbackground=c["entry_bg"], background=c["card_bg"], foreground=c["entry_fg"], padding=6)
        style.map("TCombobox", fieldbackground=[("readonly", c["entry_bg"])], selectbackground=[("readonly", c["accent"])], selectforeground=[("readonly", c["accent_text"])])
        self.option_add("*TCombobox*Listbox.background", c["entry_bg"])
        self.option_add("*TCombobox*Listbox.foreground", c["entry_fg"])
        self.option_add("*TCombobox*Listbox.selectBackground", c["tree_sel"])
        self.option_add("*TCombobox*Listbox.selectForeground", c["entry_fg"])
        self.option_add("*TCombobox*Listbox.highlightBackground", c["border"])
        self.option_add("*TCombobox*Listbox.highlightColor", c["accent"])
        self.option_add("*TCombobox*Listbox.borderWidth", 0)
        self._retint_existing_combobox_popdowns(c)

        style.configure("TEntry", fieldbackground=c["entry_bg"], foreground=c["entry_fg"], padding=7)
        style.map("TEntry", fieldbackground=[("focus", c["entry_bg"])])
        style.configure("TNotebook", background=c["card_bg"], borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", background=c["card_bg"], foreground=c["fg"], padding=[18, 11], font=("Segoe UI Semibold", base), borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", c["accent"]), ("active", c["entry_bg"])], foreground=[("selected", c["accent_text"]), ("active", c["fg"])])

        style.configure("Treeview", background=c["tree_bg"], foreground=c["tree_fg"], fieldbackground=c["tree_bg"], borderwidth=0, rowheight=max(34, (base + 7) * 2))
        style.map("Treeview", background=[("selected", c["tree_sel"])], foreground=[("selected", c["fg"])])
        style.configure(
            "Treeview.Heading",
            background=c["entry_bg"], foreground=c["fg"],
            font=("Segoe UI Semibold", base, "bold"), padding=(11, 9), relief="flat",
            bordercolor=c["border"], lightcolor=c["entry_bg"], darkcolor=c["entry_bg"]
        )
        style.map(
            "Treeview.Heading",
            background=[("active", c["entry_bg"]), ("pressed", c["tree_sel"]), ("!active", c["entry_bg"])],
            foreground=[("active", c["fg"]), ("pressed", c["fg"]), ("!active", c["fg"])],
            relief=[("pressed", "flat"), ("active", "flat"), ("!active", "flat")],
            bordercolor=[("active", c["accent"]), ("pressed", c["accent"]), ("!active", c["border"])],
            lightcolor=[("active", c["entry_bg"]), ("pressed", c["tree_sel"]), ("!active", c["entry_bg"])],
            darkcolor=[("active", c["entry_bg"]), ("pressed", c["tree_sel"]), ("!active", c["entry_bg"])],
        )

        scrollbar_options = {
            "background": c["card_bg"],
            "troughcolor": c["bg"],
            "bordercolor": c["border"],
            "darkcolor": c["border"],
            "lightcolor": c["border"],
            "arrowcolor": c["fg"],
            "relief": "flat",
            "borderwidth": 0,
            "gripcount": 0,
            "arrowsize": 12,
        }
        for scrollbar_style in (
            "TScrollbar", "Vertical.TScrollbar", "Horizontal.TScrollbar"
        ):
            style.configure(scrollbar_style, **scrollbar_options)
            style.map(
                scrollbar_style,
                background=[("pressed", c["accent"]), ("active", c["tree_sel"])],
                arrowcolor=[("pressed", c["accent_text"]), ("active", c["fg"])],
            )
        style.configure("Vertical.TScrollbar", width=14)
        style.configure("Horizontal.TScrollbar", width=14)

        living_panes = []
        for pane in getattr(self, "_themed_panedwindows", []):
            try:
                if not pane.winfo_exists():
                    continue
                pane.configure(
                    background=c["bg"],
                    sashrelief="flat",
                    borderwidth=0,
                )
                living_panes.append(pane)
            except tk.TclError:
                continue
        self._themed_panedwindows = living_panes

        self._retint_native_widgets(c)
        if hasattr(self, "accounts_tree"):
            self.accounts_tree.tag_configure("valid", foreground="#35c76f")
            self.accounts_tree.tag_configure("limited", foreground="#e5b94b")
            self.accounts_tree.tag_configure("technical", foreground="#f08c46")
            self.accounts_tree.tag_configure("invalid", foreground="#ef5b67")
            self.accounts_tree.tag_configure("unchecked", foreground="#9aa4b2")
            self.accounts_tree.tag_configure("stripe_even", background=c["tree_bg"])
            self.accounts_tree.tag_configure("stripe_odd", background=c["entry_bg"])

    def _retint_native_widgets(self, colors):
        """Retint native Tk widgets that ttk themes do not cover."""
        pending = [self]
        while pending:
            parent = pending.pop()
            try:
                children = parent.winfo_children()
            except tk.TclError:
                continue
            pending.extend(children)
            for widget in children:
                try:
                    if isinstance(widget, tk.Toplevel):
                        widget.configure(background=colors["bg"])
                    elif isinstance(widget, tk.Text):
                        is_log = bool(getattr(widget, "_theme_log_widget", False))
                        foreground = colors["log_fg"] if is_log else colors["entry_fg"]
                        widget.configure(
                            background=colors["log_bg"] if is_log else colors["entry_bg"],
                            foreground=foreground,
                            insertbackground=foreground,
                            selectbackground=colors["tree_sel"],
                            selectforeground=colors["entry_fg"],
                            highlightbackground=colors["border"],
                            highlightcolor=colors["accent"],
                        )
                    elif isinstance(widget, tk.Canvas):
                        widget.configure(
                            background=colors["bg"],
                            highlightbackground=colors["border"],
                        )
                except tk.TclError:
                    continue

    def _retint_existing_combobox_popdowns(self, colors):
        """Apply the selected palette to already-created combobox dropdowns."""
        pending = [self]
        while pending:
            parent = pending.pop()
            try:
                children = parent.winfo_children()
            except tk.TclError:
                continue
            pending.extend(children)
            for widget in children:
                if not isinstance(widget, ttk.Combobox):
                    continue
                try:
                    popdown = widget.tk.call(
                        "ttk::combobox::PopdownWindow", str(widget)
                    )
                    listbox = f"{popdown}.f.l"
                    if bool(int(widget.tk.call("winfo", "exists", listbox))):
                        widget.tk.call(
                            listbox,
                            "configure",
                            "-background", colors["entry_bg"],
                            "-foreground", colors["entry_fg"],
                            "-selectbackground", colors["tree_sel"],
                            "-selectforeground", colors["entry_fg"],
                            "-highlightbackground", colors["border"],
                            "-highlightcolor", colors["accent"],
                            "-borderwidth", 0,
                        )
                except tk.TclError:
                    continue

    def _create_deferred_panedwindow(self, parent, orient="horizontal"):
        """Create a native live-resizing splitter without proxy/guide artifacts."""
        colors = THEMES.get(
            self.current_theme_name, THEMES["🌙 Тёмная (Dark Slate)"]
        )
        pane = tk.PanedWindow(
            parent,
            orient=orient,
            opaqueresize=True,
            sashwidth=6,
            sashrelief="flat",
            sashpad=2,
            showhandle=False,
            borderwidth=0,
            relief="flat",
            background=colors["bg"],
        )
        # Native live resizing is more stable on Windows than the old proxy
        # guide. It also prevents stale cyan guide lines after drag/release.
        self._themed_panedwindows.append(pane)
        return pane

    @staticmethod
    def _paned_sash_index(pane, event):
        try:
            identified = pane.identify(event.x, event.y)
        except tk.TclError:
            return None
        if not identified:
            return None
        if not isinstance(identified, (tuple, list)):
            identified = (identified,)
        if len(identified) < 2 or str(identified[1]) not in {"sash", "handle"}:
            return None
        try:
            return int(identified[0])
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _deferred_sash_coordinate(pane, event):
        horizontal = str(pane.cget("orient")) == "horizontal"
        maximum = pane.winfo_width() if horizontal else pane.winfo_height()
        raw = event.x if horizontal else event.y
        return max(0, min(int(raw), max(0, int(maximum))))

    def _place_deferred_sash_guide(self, pane, coordinate):
        state = getattr(pane, "_deferred_sash_drag", None)
        if not state:
            return
        guide = state["guide"]
        thickness = int(pane.cget("sashwidth") or 8)
        if str(pane.cget("orient")) == "horizontal":
            guide.place(x=max(0, coordinate - thickness // 2), y=0,
                        width=thickness, relheight=1)
        else:
            guide.place(x=0, y=max(0, coordinate - thickness // 2),
                        height=thickness, relwidth=1)
        guide.lift()

    def _begin_deferred_sash_drag(self, pane, event):
        sash_index = self._paned_sash_index(pane, event)
        if sash_index is None:
            return None
        colors = THEMES.get(
            self.current_theme_name, THEMES["🌙 Тёмная (Dark Slate)"]
        )
        guide = tk.Frame(
            pane, background=colors["accent"], borderwidth=0,
            highlightthickness=0, takefocus=False,
        )
        coordinate = self._deferred_sash_coordinate(pane, event)
        pane._deferred_sash_drag = {
            "index": sash_index,
            "coordinate": coordinate,
            "guide": guide,
        }
        pane.configure(
            cursor=(
                "sb_h_double_arrow"
                if str(pane.cget("orient")) == "horizontal"
                else "sb_v_double_arrow"
            )
        )
        self._place_deferred_sash_guide(pane, coordinate)
        return "break"

    def _move_deferred_sash_drag(self, pane, event):
        state = getattr(pane, "_deferred_sash_drag", None)
        if not state:
            return None
        coordinate = self._deferred_sash_coordinate(pane, event)
        state["coordinate"] = coordinate
        self._place_deferred_sash_guide(pane, coordinate)
        return "break"

    def _finish_deferred_sash_drag(self, pane, event=None):
        state = getattr(pane, "_deferred_sash_drag", None)
        if not state:
            return None
        if event is not None:
            state["coordinate"] = self._deferred_sash_coordinate(pane, event)
        try:
            state["guide"].destroy()
            coordinate = state["coordinate"]
            if str(pane.cget("orient")) == "horizontal":
                pane.sash_place(state["index"], coordinate, 0)
            else:
                pane.sash_place(state["index"], 0, coordinate)
        finally:
            pane._deferred_sash_drag = None
            try:
                pane.configure(cursor="")
            except tk.TclError:
                pass
        return "break"

    def _cancel_deferred_sash_drag(self, pane):
        state = getattr(pane, "_deferred_sash_drag", None)
        if not state:
            return None
        try:
            state["guide"].destroy()
        finally:
            pane._deferred_sash_drag = None
            try:
                pane.configure(cursor="")
            except tk.TclError:
                pass
        return "break"

    def _build_ui(self):
        # Header: title/actions on the first row, readable status cards below.
        header = ttk.Frame(self, padding=(18, 12, 18, 4), style="Toolbar.TFrame")
        header.pack(fill="x")

        header_top = ttk.Frame(header, style="Toolbar.TFrame")
        header_top.pack(fill="x")
        title_block = ttk.Frame(header_top, style="Toolbar.TFrame")
        title_block.pack(side="left")
        ttk.Label(title_block, text="Telegram Account Manager", style="Title.TLabel").pack(anchor="w")
        ttk.Label(title_block, text="Сессии · этапы · проверки · защита", style="Subtitle.TLabel").pack(anchor="w", pady=(1, 0))

        header_actions = ttk.Frame(header_top, style="Toolbar.TFrame")
        header_actions.pack(side="right")
        ttk.Button(
            header_actions, text="⚙️ Настройки", style="Accent.TButton",
            command=self.open_settings_hub
        ).pack(side="left", padx=(0, 8))

        # Problems live inside Health; only the counter stays on the top bar.
        self.health_button_var = tk.StringVar(value="🩺 Здоровье")
        ttk.Button(
            header_actions, textvariable=self.health_button_var,
            style="Success.TButton", command=self.open_health_analytics
        ).pack(side="left", padx=(0, 8))

        monitor_icon = self._make_toolbar_monitor_icon(20)
        ttk.Button(
            header_actions, text="Монитор автопилота",
            image=monitor_icon, compound="left",
            style="Secondary.TButton", command=self.open_autopilot_dashboard
        ).pack(side="left", padx=(0, 6))

        # Compact notification control in the corner.
        self.notification_button_var = tk.StringVar(value="🔔0")
        ttk.Button(
            header_actions,
            textvariable=self.notification_button_var,
            style="Secondary.TButton",
            width=5,
            command=self.open_notification_center,
        ).pack(side="left")

        dash_frame = ttk.Frame(header, style="Toolbar.TFrame")
        dash_frame.pack(fill="x", pady=(12, 2))
        self.stats_var = tk.StringVar(value="Аккаунты 0 · Здоровы 0 · Внимание 0")
        self.proxy_stats_var = tk.StringVar(value="Прокси 0 · Работают 0 · Проверить 0")
        self.safe_mode_var = tk.StringVar(value="Автопилот: выключен")

        def status_card(parent, icon, variable):
            card = ttk.Frame(parent, padding=(14, 10), style="StatusCard.TFrame")
            card.pack(side="left", padx=(0, 10))
            ttk.Label(card, text=icon, style="StatusCard.TLabel").pack(side="left", padx=(0, 7))
            ttk.Label(card, textvariable=variable, style="StatusCard.TLabel").pack(side="left")
            return card

        status_card(dash_frame, "👥", self.stats_var)
        status_card(dash_frame, "🌐", self.proxy_stats_var)
        status_card(dash_frame, "🚀", self.safe_mode_var)

        body = self._create_deferred_panedwindow(self, orient="horizontal")
        body.pack(fill="both", expand=True, padx=16, pady=(8, 14))

        left = ttk.Frame(body, padding=12, style="Panel.TFrame")
        right = ttk.Frame(body, padding=12, style="Panel.TFrame")
        body.add(left, stretch="always", minsize=460)
        body.add(right, stretch="always", minsize=390)

        # Reserve critical controls before expandable tables claim vertical space.
        account_footer = ttk.Frame(left)
        account_footer.pack(side="bottom", fill="x")
        right_log_footer = ttk.Frame(right)
        right_log_footer.pack(side="bottom", fill="x")
        self._main_body = body
        self._main_body_compact = None
        body.bind("<Configure>", self._adjust_main_body_density, add="+")

        top_acc_bar = ttk.Frame(left)
        top_acc_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(top_acc_bar, text="👥 Аккаунты и Session", style="Section.TLabel").pack(side="left")
        # The input below is already the unified search; a second long label
        # unnecessarily increased the minimum width of this entire pane.

        account_search_bar = ttk.Frame(left)
        account_search_bar.pack(fill="x", pady=(4, 7))
        self.search_var = tk.StringVar(
            value=str(self.config_data.get("ui_account_search", "") or "")
        )
        search_entry = ttk.Entry(account_search_bar, textvariable=self.search_var)
        self.account_search_entry = search_entry
        search_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        search_entry.bind("<KeyRelease>", self._schedule_unified_search_refresh)
        search_entry.bind("<Return>", self._activate_first_unified_search_result)
        search_entry.bind("<Escape>", lambda _e: self._close_unified_search_popup())
        ttk.Button(
            account_search_bar, text="✕", width=3,
            command=self._clear_unified_search
        ).pack(side="left")

        account_filter_bar = ttk.Frame(left)
        account_filter_bar.pack(fill="x", pady=(0, 8))
        self.status_filter_button = ttk.Button(
            account_filter_bar,
            text="Статус: все",
            width=17,
            command=self._open_status_filter_dialog,
        )
        for col in range(3):
            account_filter_bar.columnconfigure(col, weight=1, uniform="filters")
        self.status_filter_button.grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        self.country_filter_button = ttk.Button(
            account_filter_bar,
            text="Страны: все",
            width=16,
            command=self._open_country_filter_dialog,
        )
        self.country_filter_button.grid(row=0, column=1, sticky="ew", padx=2, pady=2)
        self.action_filter_button = ttk.Button(
            account_filter_bar,
            text="Требуют действий: все",
            width=22,
            command=self._open_action_filter_dialog,
        )
        self.action_filter_button.grid(row=0, column=2, sticky="ew", padx=2, pady=2)
        self.twofa_filter_button = ttk.Button(
            account_filter_bar,
            text="2FA: любая",
            width=14,
            command=self._open_twofa_filter_dialog,
        )
        self.twofa_filter_button.grid(row=1, column=0, sticky="ew", padx=2, pady=2)
        self.profile_filter_button = ttk.Button(
            account_filter_bar,
            text="⚙ Расширенные фильтры",
            width=21,
            command=self._open_profile_filter_dialog,
        )
        self.profile_filter_button.grid(row=1, column=1, sticky="ew", padx=2, pady=2)
        ttk.Button(
            account_filter_bar,
            text="Сбросить",
            command=self._clear_account_extra_filters,
        ).grid(row=1, column=2, sticky="ew", padx=2, pady=2)
        self._update_account_filter_button_labels()

        accounts_table = ttk.Frame(left)
        accounts_table.pack(fill="both", expand=True, pady=(0, 4))
        accounts_table.rowconfigure(0, weight=1)
        accounts_table.columnconfigure(0, weight=1)
        self.accounts_tree = ttk.Treeview(
            accounts_table,
            columns=(
                "phone", "folder", "state", "age", "country", "export", "stage",
                "next_step", "health", "status", "proxy"
            ),
            show="headings", height=4, selectmode="extended"
        )
        for col, text, width in [
            ("phone", "Телефон", 115), ("folder", "Папка", 105), ("state", "Состояние", 95),
            ("age", "Возраст", 70), ("country", "Страна", 95),
            ("export", "Экспорт", 120),
            ("stage", "Этап", 150), ("next_step", "Следующий шаг", 165),
            ("health", "Здоровье", 95),
            ("status", "Статус", 120), ("proxy", "Прокси", 115)
        ]:
            self.accounts_tree.heading(col, text=text, command=lambda c=col: self._sort_accounts(c))
            self.accounts_tree.column(col, width=width, minwidth=60)
        accounts_x_scroll = ttk.Scrollbar(
            accounts_table, orient="horizontal", command=self.accounts_tree.xview
        )
        accounts_y_scroll = ttk.Scrollbar(
            accounts_table, orient="vertical", command=self.accounts_tree.yview
        )
        self.accounts_tree.configure(
            xscrollcommand=accounts_x_scroll.set,
            yscrollcommand=accounts_y_scroll.set
        )
        self.accounts_tree.grid(row=0, column=0, sticky="nsew")
        accounts_y_scroll.grid(row=0, column=1, sticky="ns")
        accounts_x_scroll.grid(row=1, column=0, sticky="ew")
        self._register_mousewheel_target(self.accounts_tree)
        self.accounts_tree.bind("<<TreeviewSelect>>", self._show_selected_account_summary)
        self.accounts_tree.bind("<Double-1>", lambda _event: self.open_account_card())
        page_bar = ttk.Frame(account_footer)
        page_bar.pack(fill="x", pady=(4, 0))
        ttk.Button(page_bar, text="‹", width=4, command=self._previous_account_page).pack(side="left")
        self.account_page_var = tk.StringVar(value="Страница 1")
        ttk.Label(page_bar, textvariable=self.account_page_var).pack(side="left", padx=8)
        ttk.Button(page_bar, text="›", width=4, command=self._next_account_page).pack(side="left")
        ttk.Label(page_bar, text="На странице:").pack(side="left", padx=(14, 4))
        self.page_size_var = tk.StringVar(value=str(self.config_data.get("account_page_size", 100)))
        page_size_box = ttk.Combobox(
            page_bar, textvariable=self.page_size_var, values=["50", "100", "250", "500", "1000"],
            state="readonly", width=7
        )
        page_size_box.pack(side="left")
        page_size_box.bind("<<ComboboxSelected>>", lambda _e: self._change_account_page_size())
        self.account_result_var = tk.StringVar(value="0 аккаунтов")
        ttk.Label(page_bar, textvariable=self.account_result_var).pack(side="right")
        self.account_summary_var = tk.StringVar(
            value="Выберите аккаунт, чтобы увидеть закреплённые API, устройство и время проверки."
        )
        ttk.Label(
            account_footer, textvariable=self.account_summary_var, wraplength=540
        ).pack(fill="x", pady=(5, 1))

        acc_bar = ttk.LabelFrame(account_footer, text="Добавление и управление", padding=(6, 4))
        acc_bar.pack(fill="x", pady=(4, 0))
        for column in range(2):
            acc_bar.columnconfigure(column, weight=1)
        ttk.Button(
            acc_bar, text="➕ Добавить / импортировать", style="Accent.TButton",
            command=self.open_manual_add
        ).grid(
            row=0, column=0, sticky="ew", padx=2, pady=2
        )
        ttk.Button(
            acc_bar, text="⚡ Управление выбранными…", command=self.open_account_actions
        ).grid(
            row=0, column=1, sticky="ew", padx=2, pady=2
        )

        ttk.Label(right, text="Панель управления", style="Section.TLabel").pack(anchor="w", pady=(0, 4))
        notebook = ttk.Notebook(right, height=240)
        notebook.pack(fill="both", expand=True, pady=(4, 6))

        tab_proxy = ttk.Frame(notebook, padding=8)
        notebook.add(tab_proxy, text="🌐 Прокси")
        proxy_table = ttk.Frame(tab_proxy)
        proxy_table.pack(fill="both", expand=True, pady=4)
        proxy_table.rowconfigure(0, weight=1)
        proxy_table.columnconfigure(0, weight=1)
        self.proxy_tree = ttk.Treeview(
            proxy_table,
            columns=(
                "name", "endpoint", "country", "status", "mode", "exits",
                "assigned", "ping"
            ),
            show="headings", height=3
        )
        for col, text, width in [
            ("name", "Название", 110), ("endpoint", "IP / Host", 145),
            ("country", "ГЕО", 95), ("status", "Статус", 90),
            ("mode", "Маршрут", 105), ("exits", "Уникальные IP", 95),
            ("assigned", "Аккаунты", 75), ("ping", "Ping", 55),
        ]:
            self.proxy_tree.heading(col, text=text)
            self.proxy_tree.column(col, width=width, minwidth=50)
        proxy_x_scroll = ttk.Scrollbar(
            proxy_table, orient="horizontal", command=self.proxy_tree.xview
        )
        proxy_y_scroll = ttk.Scrollbar(
            proxy_table, orient="vertical", command=self.proxy_tree.yview
        )
        self.proxy_tree.configure(
            xscrollcommand=proxy_x_scroll.set,
            yscrollcommand=proxy_y_scroll.set
        )
        self.proxy_tree.grid(row=0, column=0, sticky="nsew")
        proxy_y_scroll.grid(row=0, column=1, sticky="ns")
        proxy_x_scroll.grid(row=1, column=0, sticky="ew")
        self._register_mousewheel_target(self.proxy_tree)

        proxy_actions = ttk.Frame(tab_proxy)
        proxy_actions.pack(fill="x", pady=(3, 0))
        for col in range(3):
            proxy_actions.columnconfigure(col, weight=1, uniform="proxyactions")
        ttk.Button(proxy_actions, text="➕ Добавить", command=self.dialog_add_proxy).grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        ttk.Button(proxy_actions, text="✏ Изменить", command=self.edit_selected_proxy).grid(row=0, column=1, sticky="ew", padx=2, pady=2)
        ttk.Button(proxy_actions, text="✓ Проверить", command=self.test_selected_proxy).grid(row=0, column=2, sticky="ew", padx=2, pady=2)
        ttk.Button(proxy_actions, text="🗑 Удалить", command=self.delete_proxy).grid(row=1, column=0, sticky="ew", padx=2, pady=2)
        ttk.Button(proxy_actions, text="🔄 Ротация", command=self.rotate_selected_proxy).grid(row=1, column=1, sticky="ew", padx=2, pady=2)
        ttk.Button(proxy_actions, text="Импорт списка", command=self.import_proxy_list_dialog).grid(row=1, column=2, sticky="ew", padx=2, pady=2)
        ttk.Button(proxy_actions, text="Проверить все", command=self.bulk_test_proxies).grid(row=2, column=0, sticky="ew", padx=2, pady=2)
        ttk.Button(proxy_actions, text="Проверить IP аккаунтов", command=self.verify_all_account_proxy_routes).grid(row=2, column=1, columnspan=2, sticky="ew", padx=2, pady=2)

        tab_bots = ttk.Frame(notebook, padding=8)
        notebook.add(tab_bots, text="🚀 Автопилот")
        self.autorun_toggle_button = ttk.Button(
            tab_bots, text="🚀 ЗАПУСТИТЬ АВТОПИЛОТ",
            style="Accent.TButton", command=self.toggle_safe_automation
        )
        self.autorun_toggle_button.pack(fill="x", ipady=8, pady=(4, 8))
        self.maintenance_button_var = tk.StringVar(value="🛠 Режим обслуживания: выключен")
        ttk.Button(
            tab_bots,
            textvariable=self.maintenance_button_var,
            command=self.toggle_maintenance_mode,
        ).pack(fill="x", pady=(0, 8))
        ttk.Label(
            tab_bots,
            text=(
                "Одна кнопка управляет всем автопилотом: проверкой сессий, этапами отлежки, "
                "оформлением профиля, 2FA, безопасной адаптацией, проверкой ограничений, "
                "разрешённым AI-автоответчиком и диагностикой."
            ),
            wraplength=430
        ).pack(anchor="w", pady=(4, 8))
        ttk.Label(
            tab_bots,
            text=(
                "При очистке недоступных session автопилот временно ставится на паузу "
                "и сам восстанавливается после завершения или отмены."
            ),
            wraplength=430
        ).pack(anchor="w", pady=(0, 10))

        tools_view = ttk.Frame(notebook)
        notebook.add(tools_view, text="🧰 Инструменты")
        tools_view.columnconfigure(0, weight=1)
        tools_view.rowconfigure(0, weight=1)
        tools_canvas = tk.Canvas(
            tools_view, height=190, highlightthickness=0, borderwidth=0,
            background=THEMES.get(
                self.current_theme_name, THEMES["🌙 Тёмная (Dark Slate)"]
            )["bg"],
        )
        tools_scroll = ttk.Scrollbar(tools_view, orient="vertical", command=tools_canvas.yview)
        tools_canvas.configure(yscrollcommand=tools_scroll.set)
        tools_canvas.grid(row=0, column=0, sticky="nsew")
        tools_scroll.grid(row=0, column=1, sticky="ns")
        tab_tools = ttk.Frame(tools_canvas, padding=8)
        tools_window = tools_canvas.create_window((0, 0), window=tab_tools, anchor="nw")
        tab_tools.bind(
            "<Configure>",
            lambda _event: tools_canvas.configure(scrollregion=tools_canvas.bbox("all")),
            add="+",
        )
        tools_canvas.bind(
            "<Configure>",
            lambda event: tools_canvas.itemconfigure(tools_window, width=max(1, event.width)),
            add="+",
        )
        self._register_mousewheel_target(tab_tools, tools_canvas)
        self._register_mousewheel_target(tools_canvas)

        database_tools = ttk.LabelFrame(tab_tools, text="Обслуживание аккаунтов", padding=8)
        database_tools.pack(fill="x", pady=(0, 8))
        ttk.Button(
            database_tools, text="Проверить и разобрать недоступные",
            style="Accent.TButton",
            command=self.check_and_review_unavailable_sessions
        ).pack(fill="x", pady=2)
        ttk.Button(
            database_tools, text="Корзина — восстановить аккаунты",
            command=self.restore_last_quarantine
        ).pack(fill="x", pady=2)
        ttk.Label(
            database_tools,
            text=(
                "Сначала программа проверяет Session. Безвозвратно недоступные аккаунты "
                "можно переместить в Корзину или удалить навсегда."
            ),
            wraplength=420,
        ).pack(anchor="w", pady=(5, 0))

        transfer_tools = ttk.LabelFrame(tab_tools, text="Экспорт и очистка", padding=8)
        transfer_tools.pack(fill="x", pady=(0, 8))
        ttk.Button(
            transfer_tools, text="Экспорт Session / TData",
            command=self.export_accounts_dialog
        ).pack(fill="x", pady=2)
        ttk.Button(
            transfer_tools, text="📊 Excel / Google Sheets",
            command=lambda: self.open_settings_hub(initial_tab="sheets")
        ).pack(fill="x", pady=2)
        ttk.Button(
            transfer_tools, text="Экспортированные — удалить по стране…",
            command=self.open_exported_accounts_cleanup_dialog
        ).pack(fill="x", pady=(4, 2))

        update_tools = ttk.LabelFrame(tab_tools, text="Обновление программы", padding=8)
        update_tools.pack(fill="x", pady=(0, 8))
        ttk.Button(
            update_tools,
            text="🧩 Применить update-ZIP и безопасно перезапустить",
            style="Accent.TButton",
            command=self.prepare_graceful_update_restart,
        ).pack(fill="x", pady=2)
        ttk.Label(
            update_tools,
            text=(
                "Программа перестаёт запускать новые задачи, дожидается текущих операций, "
                "делает снимок состояния, закрывается и сама запускает Launcher. "
                "Launcher применит ZIP из папки UPDATE и вернёт программу в работу."
            ),
            wraplength=420,
        ).pack(anchor="w", pady=(5, 0))

        backup_tools = ttk.LabelFrame(tab_tools, text="Резервные копии", padding=8)
        backup_tools.pack(fill="x")
        for column in range(2):
            backup_tools.columnconfigure(column, weight=1)
        ttk.Button(
            backup_tools, text="Создать копию",
            command=self.create_manual_backup
        ).grid(row=0, column=0, sticky="ew", padx=(0, 3), pady=2)
        ttk.Button(
            backup_tools, text="Восстановить копию",
            command=self.restore_backup_dialog
        ).grid(row=0, column=1, sticky="ew", padx=(3, 0), pady=2)
        ttk.Button(
            backup_tools, text="Снимки состояния",
            command=self.open_state_snapshots
        ).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 2))
        ttk.Label(
            backup_tools,
            text="Копия содержит базу, настройки и файлы Session.",
            wraplength=420,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(5, 0))

        log_heading = ttk.Frame(right_log_footer)
        log_heading.pack(fill="x", pady=(4, 2))
        ttk.Label(log_heading, text="🧾 Лог выполнения", style="Section.TLabel").pack(side="left")
        ttk.Button(log_heading, text="Очистить", command=self.clear_log).pack(side="right")
        self.log_text = self._create_themed_text(
            right_log_footer, log=True, height=3, wrap="word", state="disabled"
        )
        self.log_text.pack(fill="x", expand=False, pady=(0, 2))

    def _adjust_main_body_density(self, event=None):
        """Keep account actions and proxy controls visible on short monitors."""
        body = getattr(self, "_main_body", None)
        if body is None or (event is not None and event.widget is not body):
            return
        try:
            body_height = body.winfo_height()
            compact = body_height < 670
            if compact == self._main_body_compact:
                return
            self._main_body_compact = compact
            self.accounts_tree.configure(height=4 if compact else 9)
            self.proxy_tree.configure(height=3 if compact else 5)
            self.log_text.configure(height=2 if compact else 6)
        except (AttributeError, tk.TclError):
            pass

    def update_dashboard(self):
        accs = self.config_data.get("accounts", [])
        # refresh_accounts already stored a health level on every account; only
        # cold records need the calculation again.
        healthy = sum(
            1
            for account in accs
            if (
                account.get("health_level")
                or calculate_account_health(account)["health_level"]
            ) == "healthy"
        )
        attention = max(0, len(accs) - healthy)
        self.stats_var.set(
            f"Аккаунты {len(accs)} · Здоровы {healthy} · Внимание {attention}"
        )
        proxies = self.config_data.get("proxies", [])
        proxy_ok = sum(1 for proxy in proxies if proxy.get("status") in {"Доступен", "Подключён"})
        proxy_attention = max(0, len(proxies) - proxy_ok)
        self.proxy_stats_var.set(
            f"Прокси {len(proxies)} · Работают {proxy_ok} · Проверить {proxy_attention}"
        )

    def _show_selected_account_summary(self, _event=None):
        selected = self.accounts_tree.selection()
        if not selected:
            self.account_summary_var.set(
                "Выберите аккаунт, чтобы увидеть закреплённые API, устройство и время проверки."
            )
            return
        if len(selected) > 1:
            self.account_summary_var.set(
                f"Выбрано аккаунтов: {len(selected)}. Используйте «Управление выбранными…» "
                "для разовых действий, проверок и массового управления."
            )
            return
        account = next(
            (item for item in self.config_data.get("accounts", []) if str(item.get("id")) == str(selected[0])),
            None
        )
        if not account:
            return
        api_profile = account.get("api_profile") if isinstance(account.get("api_profile"), dict) else {}
        client_profile = (
            account.get("client_profile")
            if isinstance(account.get("client_profile"), dict) else {}
        )
        api_name = (
            client_profile.get("name") or api_profile.get("name")
            or api_profile.get("api_id") or "не назначен"
        )
        api_id = client_profile.get("api_id") or api_profile.get("api_id") or "—"
        device = account.get("device_info") or "не назначено"
        profile_status = {
            "locked": "закреплён",
            "legacy_review": "старый · проверить",
            "review": "проверить",
            "needs_review": "ошибка профиля",
            "unassigned": "не назначен",
        }.get(account.get("client_profile_status"), account.get("client_profile_status") or "не назначен")
        app_version = client_profile.get("app_version") or "—"
        locale = "/".join(filter(None, (
            str(client_profile.get("lang_code", "")),
            str(client_profile.get("system_lang_code", "")),
        ))) or "—"
        assigned_proxy = self.auth.proxy_by_id(account.get("proxy_id"))
        if assigned_proxy:
            route_label = (
                "Sticky" if proxy_route_mode(assigned_proxy) == "sticky_gateway" else "1:1"
            )
            proxy_mode = (
                f"Proxy: {assigned_proxy.get('name') or assigned_proxy.get('host')} · "
                f"{route_label} · {account.get('proxy_route_status', 'unverified')} · "
                f"IP {account.get('proxy_exit_ip') or 'ещё не зафиксирован'} · "
                f"GEO {account.get('proxy_exit_country_code') or account.get('proxy_exit_country') or '—'} · "
                f"fail-closed {'вкл.' if account.get('proxy_required') else 'выкл.'}"
            )
        else:
            proxy_mode = "Прямое соединение"
        last_check = account.get("last_health_check_at") or "ещё не выполнялась"
        plan = self.lifecycle_plan(account)
        profile_plan = f"после {plan['profile_days']} полных суток" if plan["profile_enabled"] else "выкл."
        twofa_plan = f"после {plan['twofa_days']} полных суток" if plan["twofa_enabled"] else "выкл."
        custom_plan = " · индивидуально" if plan["custom"] else ""
        visible_gender = PROFILE_GENDER_LABELS.get(
            normalize_profile_gender(account.get("profile_gender")), "ещё не выбран"
        )
        avatar_state = {
            True: "аватар есть", False: "аватара нет", None: "аватар не проверен",
        }.get(account.get("profile_has_avatar"), "аватар не проверен")
        username_state = "username есть" if account.get("username") else "username отсутствует"
        health = calculate_account_health(account)
        spam_label = {
            "clear": "ограничений нет", "limited": "ограничен",
            "temporary": "временно ограничен", "permanent": "постоянно ограничен",
            "unknown": "нужна проверка", "error": "ошибка проверки",
            "not_checked": "не проверен",
        }.get(account.get("spam_bot_status"), "не проверен")
        adaptation_label = self.adaptation_progress_text(account)
        export_label = self.account_export_label(account)
        export_count = max(0, int(account.get("export_count", 0) or 0))
        self.account_summary_var.set(
            f"Прошло полных суток: {self.account_age_days(account)} · День {self.account_day_number(account)}  •  Сейчас: {self.lifecycle_progress_text(account)}\n"
            f"План{custom_plan}: оформление {profile_plan} → 2FA {twofa_plan}  •  "
            f"Клиент: {api_name} · API {api_id} · профиль {profile_status}\n"
            f"Оформление: {visible_gender} · {avatar_state} · {username_state}\n"
            f"Здоровье: {health['health_score']}/100 · {health['health_label']} · SpamBot: {spam_label} · "
            f"{adaptation_label}\n"
            f"Устройство: {device} · Telegram {app_version} · язык {locale}\n"
            f"{proxy_mode}  •  Проверка: {last_check}\n"
            f"Экспорт: {export_label} · успешных экспортов {export_count}"
        )

    def selected_accounts(self):
        selected_ids = {str(item) for item in self.accounts_tree.selection()}
        return [
            account for account in self.config_data.get("accounts", [])
            if str(account.get("id", "")) in selected_ids
        ]

    def proxy_event(self, proxy, event, details=None):
        if not isinstance(proxy, dict):
            return
        events = proxy.setdefault("events", [])
        if not isinstance(events, list):
            events = []
            proxy["events"] = events
        safe_details = {}
        for key, value in (details or {}).items():
            # URL ротации, логин и пароль в журнал не попадают.
            if str(key).lower() in {"password", "user", "username", "rotation_url"}:
                continue
            safe_details[str(key)[:40]] = str(value)[:300]
        events.append({
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": str(event)[:50],
            "details": safe_details,
        })
        proxy["events"] = events[-50:]
        self.persist_config()

    def proxy_assigned_accounts(self, proxy_id):
        return [
            account for account in self.config_data.get("accounts", [])
            if str(account.get("proxy_id", "")) == str(proxy_id or "")
        ]

    def refresh_proxy_table(self):
        self.proxy_tree.delete(*self.proxy_tree.get_children())
        for p in self.config_data.get("proxies", []):
            assigned = len(self.proxy_assigned_accounts(p.get("id")))
            exits = self.auth.proxy_exit_stats(p.get("id"))
            status = "Выключен" if not p.get("enabled", True) else str(p.get("status", "Не проверен"))
            latency = self.auth._positive_int(p.get("last_latency_ms", 0), 0, 0)
            ping = f"{latency} ms" if latency else "—"
            self.proxy_tree.insert(
                "", "end", iid=p["id"],
                values=(
                    p.get("name") or f"Proxy {p.get('id', '')}",
                    f"{p.get('host', '')}:{p.get('port', '')}", p.get("country", ""),
                    status,
                    "Sticky" if proxy_route_mode(p) == "sticky_gateway" else "1:1",
                    (
                        f"{exits['unique']}/{exits['verified']}"
                        + (f" ⚠{exits['conflicts']}" if exits["conflicts"] else "")
                        + (f" ⛔{exits['blocked']}" if exits["blocked"] else "")
                    ),
                    f"{assigned}/{self.auth._positive_int(p.get('max_accounts', 1), 1, 1)}",
                    ping,
                )
            )
        self.update_dashboard()

    def dialog_add_proxy(self, existing=None):
        existing = existing if isinstance(existing, dict) else None
        win = self._create_toplevel()
        win.title("Изменить прокси" if existing else "Добавить прокси")
        self._size_dialog(
            win, width_ratio=0.62, height_ratio=0.86,
            max_width=980, max_height=900, min_width=840, min_height=720,
        )
        win.transient(self)
        win.grab_set()

        shell = ttk.Frame(win, padding=(18, 16, 18, 14))
        shell.pack(fill="both", expand=True)
        body_holder, form = self._create_adaptive_scroll_body(shell, padding=(4, 2, 8, 2))
        body_holder.pack(fill="both", expand=True)
        form.columnconfigure(1, weight=1)

        p_vars = {
            "name": tk.StringVar(value=str((existing or {}).get("name", ""))),
            "host": tk.StringVar(value=str((existing or {}).get("host", ""))),
            "port": tk.StringVar(value=str((existing or {}).get("port", ""))),
            "user": tk.StringVar(value=str((existing or {}).get("user", ""))),
            "pwd": tk.StringVar(value=str((existing or {}).get("password", ""))),
            "type": tk.StringVar(value=str((existing or {}).get("type", "socks5"))),
            "country": tk.StringVar(value=str((existing or {}).get("country", "🇺🇦 Украина"))),
            "route_mode": tk.StringVar(value=(
                "Sticky-шлюз: отдельная Session каждому аккаунту"
                if proxy_route_mode(existing or {}) == "sticky_gateway"
                else "Отдельный прокси: только один аккаунт"
            )),
            "sticky_template": tk.StringVar(value=str((existing or {}).get("sticky_route_template", ""))),
            "sticky_rot_template": tk.StringVar(value=str((existing or {}).get("sticky_rotation_url_template", ""))),
            "rot_url": tk.StringVar(value=str((existing or {}).get("rotation_url", ""))),
            "sticky": tk.StringVar(value=str((existing or {}).get(
                "sticky_minutes", self.config_data.get("proxy_default_sticky_minutes", 30)
            ))),
            "parallel": tk.StringVar(value=str((existing or {}).get(
                "max_parallel", self.config_data.get("proxy_default_max_parallel", 1)
            ))),
            "max_accounts": tk.StringVar(value=str((existing or {}).get(
                "max_accounts", self.config_data.get("proxy_default_max_accounts", 1)
            ))),
            "enabled": tk.BooleanVar(value=bool((existing or {}).get("enabled", True))),
        }

        fields = [
            ("Название:", "name", None),
            ("Тип:", "type", ["socks5", "http"]),
            ("IP / Хост:", "host", None),
            ("Порт:", "port", None),
            ("Логин (опционально):", "user", None),
            ("Пароль (опционально):", "pwd", "password"),
            ("ГЕО (Страна):", "country", list(COUNTRIES_MAP.keys())),
            ("Режим:", "route_mode", [
                "Отдельный прокси: только один аккаунт",
                "Sticky-шлюз: отдельная Session каждому аккаунту",
            ]),
            ("Sticky-шаблон proxy:", "sticky_template", None),
            ("Ротация одной Session:", "sticky_rot_template", None),
            ("Общий URL ротации:", "rot_url", None),
            ("Sticky-период, минут:", "sticky", None),
            ("Одновременно подключённых Session:", "parallel", None),
            ("Лимит назначаемых аккаунтов:", "max_accounts", None),
        ]
        for row_index, (label, key, kind) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row_index, column=0, sticky="w", pady=4)
            if isinstance(kind, list):
                widget = ttk.Combobox(form, textvariable=p_vars[key], values=kind, state="readonly", width=42)
            else:
                widget = ttk.Entry(form, textvariable=p_vars[key], show="*" if kind == "password" else "")
            widget.grid(row=row_index, column=1, sticky="ew", padx=(18, 0), pady=5)
        ttk.Checkbutton(
            form, text="Прокси включён и доступен для назначения", variable=p_vars["enabled"]
        ).grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=(8, 3))
        ttk.Label(
            form,
            text=(
                "Обычный прокси используется по схеме 1 прокси = 1 аккаунт. "
                "Для Sticky-шлюза укажите URL с {session}, например "
                "socks5://login-session-{session}:pass@host:port. Программа создаёт отдельный token и "
                "проверяет выходной IP каждого аккаунта. «Лимит назначаемых» задаёт число аккаунтов на шлюзе, "
                "а «Одновременно подключённых Session» — число одновременных соединений."
            ),
            wraplength=820
        ).grid(row=len(fields) + 1, column=0, columnspan=2, sticky="w", pady=(4, 2))

        def save():
            try:
                proxy_port = int(p_vars["port"].get().strip())
                sticky_minutes = max(0, int(p_vars["sticky"].get().strip()))
                max_parallel = max(1, int(p_vars["parallel"].get().strip()))
                max_accounts = max(1, int(p_vars["max_accounts"].get().strip()))
            except ValueError:
                return messagebox.showerror(
                    "Ошибка", "Порт, Sticky и лимиты должны быть целыми числами.", parent=win
                )
            if not 1 <= proxy_port <= 65535:
                return messagebox.showerror("Ошибка", "Порт должен быть от 1 до 65535.", parent=win)
            proxy_user = p_vars["user"].get().strip()
            proxy_password = p_vars["pwd"].get().strip()
            if bool(proxy_user) != bool(proxy_password):
                return messagebox.showerror(
                    "Ошибка", "Для авторизации укажите и логин, и пароль.", parent=win
                )
            new_values = {
                "name": p_vars["name"].get().strip()[:80],
                "type": p_vars["type"].get(), "host": p_vars["host"].get().strip(),
                "port": str(proxy_port), "user": proxy_user,
                "password": proxy_password, "country": p_vars["country"].get(),
                "account_route_mode": (
                    "sticky_gateway" if p_vars["route_mode"].get().startswith("Sticky-шлюз")
                    else "exclusive"
                ),
                "sticky_route_template": p_vars["sticky_template"].get().strip(),
                "sticky_rotation_url_template": p_vars["sticky_rot_template"].get().strip(),
                "rotation_url": p_vars["rot_url"].get().strip(),
                "sticky_minutes": sticky_minutes,
                "max_parallel": max_parallel,
                "max_accounts": max_accounts,
                "enabled": bool(p_vars["enabled"].get()),
            }
            if new_values["account_route_mode"] == "exclusive":
                new_values["max_accounts"] = 1
                new_values["max_parallel"] = 1
            if not new_values["host"] or not new_values["port"]:
                messagebox.showerror("Ошибка", "IP и Порт обязательны!", parent=win)
                return
            if any(char.isspace() for char in new_values["host"]):
                return messagebox.showerror("Ошибка", "Хост прокси не должен содержать пробелы.", parent=win)
            if new_values["rotation_url"] and not new_values["rotation_url"].lower().startswith(("https://", "http://")):
                return messagebox.showerror(
                    "Ошибка", "URL ротации должен начинаться с https:// или http://.", parent=win
                )
            if new_values["account_route_mode"] == "sticky_gateway":
                template = new_values["sticky_route_template"]
                if "{session}" not in template:
                    return messagebox.showerror(
                        "Ошибка Sticky-шлюза",
                        "В Sticky-шаблоне должен присутствовать маркер {session}.",
                        parent=win,
                    )
                sample_route = render_proxy_route(new_values, "sample1234")
                if not sample_route or parse_proxy_universal(sample_route) is None:
                    return messagebox.showerror(
                        "Ошибка Sticky-шлюза",
                        "После подстановки {session} получается некорректный URL прокси.",
                        parent=win,
                    )
                rotation_template = new_values["sticky_rotation_url_template"]
                if rotation_template and (
                    "{session}" not in rotation_template
                    or not rotation_template.lower().startswith(("https://", "http://"))
                ):
                    return messagebox.showerror(
                        "Ошибка Sticky-шлюза",
                        "URL ротации одной Session должен начинаться с http(s):// и содержать {session}.",
                        parent=win,
                    )
            proxies = self.config_data.get("proxies", [])
            candidate_string = (
                format_proxy_string(new_values),
                new_values["account_route_mode"],
                new_values["sticky_route_template"],
            )
            if any(
                (
                    format_proxy_string(item),
                    proxy_route_mode(item),
                    str(item.get("sticky_route_template", "") or ""),
                ) == candidate_string
                and (not existing or str(item.get("id")) != str(existing.get("id")))
                for item in proxies
            ):
                return messagebox.showerror("Ошибка", "Такой прокси уже есть в списке.", parent=win)
            if existing:
                if self.auth.connected_proxy_sessions(existing.get("id")):
                    return messagebox.showwarning(
                        "Прокси используется",
                        "Нельзя менять параметры, пока через этот прокси открыты Session.",
                        parent=win
                    )
                identity_changed = any(
                    str(existing.get(key, "")) != str(new_values.get(key, ""))
                    for key in (
                        "type", "host", "port", "user", "password", "country",
                        "account_route_mode", "sticky_route_template"
                    )
                )
                existing.update(new_values)
                existing["status"] = "Изменён"
                existing["last_error"] = ""
                if identity_changed:
                    existing["geo_verified"] = False
                    existing["geo_mismatch"] = False
                    existing["assignment_eligible"] = False
                    existing["last_ip"] = ""
                    existing["last_country"] = ""
                    existing["observed_country_code"] = ""
                    for account in self.proxy_assigned_accounts(existing.get("id")):
                        account["proxy_route_session"] = ""
                        self.auth._clear_account_proxy_identity(account)
                        account["proxy"] = ""
                        account["proxy_assignment_done"] = False
                self.proxy_event(existing, "updated")
            else:
                new_proxy = {
                    "id": str(uuid.uuid4())[:8],
                    **new_values,
                    "status": "Не проверен", "last_error": "",
                    "last_check_at": "", "last_latency_ms": 0,
                    "last_ip": "", "last_country": "",
                    "observed_country_code": "", "last_region": "",
                    "geo_verified": False, "geo_mismatch": False,
                    "assignment_eligible": False,
                    "last_rotation_at": "", "next_rotation_at": "",
                    "events": [],
                }
                proxies.append(new_proxy)
                self.proxy_event(new_proxy, "created")
            self.config_data["proxies"] = proxies
            self.persist_config()
            self.refresh_proxy_table()
            win.destroy()

        footer = ttk.Frame(shell)
        footer.pack(fill="x", pady=(12, 0))
        ttk.Separator(footer, orient="horizontal").pack(fill="x", pady=(0, 10))
        ttk.Button(footer, text="💾 Сохранить", style="Accent.TButton", command=save).pack(
            fill="x"
        )

    def edit_selected_proxy(self):
        selected = self.proxy_tree.selection()
        if not selected:
            proxies_exist = bool(self.config_data.get("proxies", []))
            return self._open_prerequisite_window(
                title="Изменение прокси",
                heading="Прокси не выбран",
                message=(
                    "Выберите один прокси в таблице, чтобы открыть его параметры."
                    if proxies_exist else
                    "Список прокси пока пуст. Сначала добавьте первый прокси."
                ),
                disabled_action_text="Сохранить изменения",
                resolve_text="Перейти к таблице" if proxies_exist else "Добавить прокси",
                resolve_command=self.proxy_tree.focus_set if proxies_exist else self.dialog_add_proxy,
            )
        proxy = next(
            (item for item in self.config_data.get("proxies", []) if str(item.get("id")) == str(selected[0])),
            None
        )
        if proxy:
            self.dialog_add_proxy(proxy)
        else:
            self._open_prerequisite_window(
                title="Изменение прокси",
                heading="Прокси больше не найден",
                message="Обновите выбор в таблице: запись могла быть удалена или список уже изменился.",
                disabled_action_text="Сохранить изменения",
                resolve_text="Перейти к таблице",
                resolve_command=self.proxy_tree.focus_set,
            )

    async def _check_proxy_record(self, proxy):
        timeout = max(1, int(self.config_data.get("proxy_test_timeout_seconds", 12) or 12))
        identity_timeout = max(1, int(self.config_data.get("proxy_identity_timeout_seconds", 12) or 12))
        try:
            route = render_proxy_route(
                proxy,
                f"check{uuid.uuid4().hex[:10]}" if proxy_route_mode(proxy) == "sticky_gateway" else "",
            )
            if not route or parse_proxy_universal(route) is None:
                raise ValueError("Не удалось сформировать проверочный маршрут прокси")
            latency = await asyncio.to_thread(test_proxy_route, route, timeout)
            identity = await asyncio.to_thread(probe_proxy_identity, route, identity_timeout)
            geo_match = country_matches_expected_geo(
                proxy.get("country"), identity.get("country"), identity.get("country_code")
            )
            proxy.update({
                "last_error": "",
                "last_check_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "last_latency_ms": latency,
                "last_ip": identity.get("ip", ""),
                "last_country": identity.get("country", ""),
                "observed_country_code": identity.get("country_code", ""),
                "last_region": identity.get("region", ""),
                "geo_verified": bool(geo_match),
                "geo_mismatch": not bool(geo_match),
                "assignment_eligible": bool(proxy.get("enabled", True)) and bool(geo_match),
                "status": "Доступен" if geo_match else "GEO не совпало",
            })
            if not geo_match and self.config_data.get("proxy_disable_on_geo_mismatch", True):
                proxy["enabled"] = False
                proxy["assignment_eligible"] = False
            self.proxy_event(proxy, "test_ok" if geo_match else "geo_mismatch", {
                "latency_ms": latency,
                "ip": identity.get("ip", ""),
                "country": identity.get("country", ""),
                "country_code": identity.get("country_code", ""),
            })
            return True, latency, identity, geo_match
        except Exception as exc:
            proxy.update({
                "status": "Ошибка",
                "last_error": str(exc)[:500],
                "last_check_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "geo_verified": False,
                "assignment_eligible": False,
            })
            self.proxy_event(proxy, "test_error", {"error": str(exc)})
            return False, 0, {}, False

    def import_proxy_list_dialog(self):
        win = self._create_toplevel()
        win.title("Импорт списка прокси")
        self._size_dialog(win, width_ratio=0.58, height_ratio=0.68, max_width=940, max_height=760, min_width=780, min_height=590)
        win.transient(self)
        win.grab_set()
        form = ttk.Frame(win, padding=15)
        form.pack(fill="both", expand=True)
        ttk.Label(
            form,
            text=(
                "По одному прокси в строке: socks5://user:pass@host:port, "
                "http://user:pass@host:port, host:port или host:port:user:pass."
            ),
            wraplength=610,
        ).pack(anchor="w", pady=(0, 8))
        raw_text = self._create_themed_text(form, height=16, wrap="none")
        raw_text.pack(fill="both", expand=True)
        options = ttk.Frame(form)
        options.pack(fill="x", pady=8)
        proxy_type_var = tk.StringVar(value="socks5")
        country_var = tk.StringVar(value="🇺🇦 Украина")
        ttk.Label(options, text="Тип для строк без схемы:").pack(side="left")
        ttk.Combobox(
            options, textvariable=proxy_type_var, values=["socks5", "http"],
            state="readonly", width=9,
        ).pack(side="left", padx=(5, 15))
        ttk.Label(options, text="Заявленное GEO:").pack(side="left")
        ttk.Combobox(
            options, textvariable=country_var, values=list(COUNTRIES_MAP.keys()),
            state="readonly", width=23,
        ).pack(side="left", padx=5)

        def do_import():
            created = 0
            skipped = 0
            errors = []
            proxies = self.config_data.setdefault("proxies", [])
            existing = {format_proxy_string(item) for item in proxies}
            for number, raw_line in enumerate(raw_text.get("1.0", "end").splitlines(), start=1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    normalized = line if "://" in line else f"{proxy_type_var.get()}://{line}"
                    parsed = parse_proxy_universal(normalized)
                    if parsed is None and "://" not in line:
                        parts = line.split(":", 3)
                        if len(parts) == 4:
                            normalized = (
                                f"{proxy_type_var.get()}://{parts[2]}:{parts[3]}@"
                                f"{parts[0]}:{parts[1]}"
                            )
                            parsed = parse_proxy_universal(normalized)
                    if parsed is None:
                        raise ValueError("неверный формат")
                    type_name = {1: "socks4", 2: "socks5", 3: "http"}[int(parsed["proxy_type"])]
                    item = {
                        "id": str(uuid.uuid4())[:8],
                        "name": f"Import {len(proxies) + 1}",
                        "type": type_name,
                        "host": parsed["addr"], "port": str(parsed["port"]),
                        "user": parsed.get("username") or "",
                        "password": parsed.get("password") or "",
                        "country": country_var.get(), "rotation_url": "",
                        "account_route_mode": "exclusive",
                        "sticky_route_template": "",
                        "sticky_rotation_url_template": "",
                        "sticky_minutes": int(self.config_data.get("proxy_default_sticky_minutes", 30) or 30),
                        "max_parallel": 1,
                        "max_accounts": 1,
                        "enabled": True, "status": "Не проверен", "last_error": "",
                        "last_check_at": "", "last_latency_ms": 0, "last_ip": "",
                        "last_country": "", "observed_country_code": "", "last_region": "",
                        "geo_verified": False, "geo_mismatch": False,
                        "assignment_eligible": False, "last_rotation_at": "",
                        "next_rotation_at": "", "events": [],
                    }
                    key = format_proxy_string(item)
                    if key in existing:
                        skipped += 1
                        continue
                    existing.add(key)
                    proxies.append(item)
                    created += 1
                except Exception as exc:
                    errors.append(f"строка {number}: {exc}")
            self.persist_config(create_snapshot=True)
            self.refresh_proxy_table()
            self.audit_event("proxy_bulk_import", details={
                "created": created, "skipped": skipped, "errors": len(errors)
            })
            win.destroy()
            messagebox.showinfo(
                "Импорт завершён",
                f"Добавлено: {created}\nДубликатов: {skipped}\nОшибок: {len(errors)}"
                + (("\n\n" + "\n".join(errors[:8])) if errors else ""),
                parent=self,
            )

        ttk.Button(form, text="Импортировать", style="Accent.TButton", command=do_import).pack(fill="x")

    def bulk_test_proxies(self):
        proxies = [item for item in self.config_data.get("proxies", []) if item.get("enabled", True)]
        if not proxies:
            return messagebox.showinfo("Проверка", "Нет включённых прокси для проверки.")

        async def _task():
            limit = min(max(1, int(self.config_data.get("ap_batch_size", 10) or 10)), len(proxies))
            semaphore = asyncio.Semaphore(limit)
            counters = {"ok": 0, "mismatch": 0, "error": 0}

            async def check_one(proxy):
                async with semaphore:
                    ok, _latency, _identity, match = await self._check_proxy_record(proxy)
                    if ok and match:
                        counters["ok"] += 1
                    elif ok:
                        counters["mismatch"] += 1
                    else:
                        counters["error"] += 1

            await asyncio.gather(*(check_one(proxy) for proxy in proxies))
            self.persist_config(create_snapshot=True)
            self.log(
                f"🌐 Проверка прокси завершена: доступно {counters['ok']}, "
                f"GEO не совпало {counters['mismatch']}, ошибок {counters['error']}."
            )
            self.after(0, self.refresh_proxy_table)

        self._submit_unique_background("_proxy_test_running", "проверка всех прокси", _task())

    def verify_all_account_proxy_routes(self):
        if self._safe_mode_running or self.auth._ai_responder_running:
            return messagebox.showinfo(
                "Есть активные Session",
                "Сначала выключите автопилот и AI, затем проверьте персональные IP аккаунтов."
            )
        accounts = [
            item for item in self.config_data.get("accounts", [])
            if item.get("proxy_id")
        ]
        if not accounts:
            return messagebox.showinfo("Проверка IP", "Нет аккаунтов с назначенными прокси.")

        async def _task():
            counters = {"verified": 0, "blocked": 0}
            unique_ips = set()
            for account in accounts:
                try:
                    await self.auth.release_account_client(account.get("session", ""))
                    identity = await self.auth.ensure_account_proxy_identity(
                        account, force=True, rotate_conflicts=True
                    )
                    if identity and identity.get("ip"):
                        unique_ips.add(identity["ip"])
                    counters["verified"] += 1
                except Exception as exc:
                    counters["blocked"] += 1
                    self.log(
                        f"⛔ [{account.get('phone') or account.get('session')}] "
                        f"маршрут заблокирован: {exc}"
                    )
            self.persist_config(create_snapshot=True)
            self.after(0, self.refresh_proxy_table)
            self.after(0, self.refresh_accounts)
            self.after(0, lambda: messagebox.showinfo(
                "Проверка IP завершена",
                f"Проверено аккаунтов: {len(accounts)}\n"
                f"Уникальных выходных IP: {len(unique_ips)}\n"
                f"Готовы: {counters['verified']}\n"
                f"Заблокированы из-за GEO/повтора/ошибки: {counters['blocked']}"
            ))

        self._submit_unique_background(
            "_proxy_routes_running", "проверка персональных IP аккаунтов", _task()
        )

    def test_selected_proxy(self):
        selected = self.proxy_tree.selection()
        if not selected:
            return messagebox.showwarning("Внимание", "Выберите прокси из списка.")
        proxy = next(
            (item for item in self.config_data.get("proxies", []) if str(item.get("id")) == str(selected[0])),
            None
        )
        if not proxy:
            return
        if not proxy.get("enabled", True):
            return messagebox.showwarning("Прокси выключен", "Сначала включите прокси в его настройках.")

        async def _task():
            self.log(f"🌐 Проверяем маршрут до Telegram через {proxy.get('host')}:{proxy.get('port')}...")
            ok, latency, identity, geo_match = await self._check_proxy_record(proxy)
            if ok and geo_match:
                self.log(
                    f"✅ Прокси доступен: {latency} ms, {identity.get('ip')}, "
                    f"{identity.get('country')} ({identity.get('country_code')})."
                )
            elif ok:
                self.log(
                    f"⛔ Прокси работает, но фактическое GEO {identity.get('country')} "
                    f"не соответствует {proxy.get('country')}; назначение заблокировано."
                )
            else:
                self.log(f"❌ Прокси не прошёл проверку: {proxy.get('last_error')}")
            self.after(0, self.refresh_proxy_table)

        self._submit_unique_background(
            "_proxy_test_running", "проверка прокси", _task()
        )

    def delete_proxy(self):
        sel = self.proxy_tree.selection()
        if not sel: return
        p_id = sel[0]
        if self.auth.connected_proxy_sessions(p_id):
            return messagebox.showwarning(
                "Прокси используется", "Через этот прокси ещё открыто соединение."
            )
        if str(self.config_data.get("proxy_discovery_proxy_id", "") or "") == str(p_id):
            return messagebox.showwarning(
                "Прокси используется",
                "Этот прокси выбран для первичной проверки Session. "
                "Сначала выберите другой в настройках «Прокси».",
            )
        assigned = [a for a in self.config_data.get("accounts", []) if a.get("proxy_id") == p_id]
        if assigned:
            return messagebox.showwarning(
                "Прокси используется",
                f"Этот прокси закреплён за {len(assigned)} аккаунт(ами). "
                "Сначала выберите для них другой прокси через кнопку «Прокси аккаунта»."
            )
        self.config_data["proxies"] = [p for p in self.config_data.get("proxies", []) if p["id"] != p_id]
        self.persist_config()
        self.refresh_proxy_table()

    def rotate_selected_account_proxy(self):
        if self.config_data.get("test_mode", False):
            return messagebox.showinfo("Тестовый режим", "Смена IP не выполняется в тестовом режиме.")
        if self._safe_mode_running or self.auth._ai_responder_running:
            return messagebox.showinfo(
                "Есть активные Session",
                "Перед сменой IP выключите автопилот и AI."
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")
        accounts = self.selected_accounts()
        if len(accounts) != 1:
            return messagebox.showwarning("Смена IP", "Выберите ровно один аккаунт.")
        account = accounts[0]
        proxy = self.auth.proxy_by_id(account.get("proxy_id"))
        if not proxy:
            return messagebox.showwarning("Смена IP", "У аккаунта нет назначенного прокси.")
        sticky_minutes = self.auth._positive_int(proxy.get("sticky_minutes", 30), 30, 0)
        last_rotation = str(account.get("proxy_route_rotated_at", "") or "")
        if last_rotation and sticky_minutes:
            try:
                elapsed = time.time() - datetime.strptime(last_rotation, "%Y-%m-%d %H:%M:%S").timestamp()
                remaining_seconds = sticky_minutes * 60 - elapsed
            except (TypeError, ValueError):
                remaining_seconds = 0
            if remaining_seconds > 0:
                return messagebox.showwarning(
                    "Sticky-период активен",
                    f"Смена IP будет доступна примерно через "
                    f"{max(1, math.ceil(remaining_seconds / 60))} мин."
                )
        if not messagebox.askyesno(
            "Сменить IP аккаунта",
            f"Аккаунт: {account.get('phone') or account.get('session')}\n"
            f"Текущий IP: {account.get('proxy_exit_ip') or 'ещё не проверен'}\n\n"
            "Будет получен новый IP только того же GEO. Продолжить?"
        ):
            return

        async def _task():
            await self.auth.release_account_client(account.get("session", ""))
            old_route = {
                key: account.get(key)
                for key in (
                    "proxy_route_session", "proxy_route_generation", "proxy_route_status",
                    "proxy_route_error", "proxy_route_signature", "proxy_exit_ip",
                    "proxy_exit_country", "proxy_exit_country_code", "proxy_exit_region",
                    "proxy_exit_verified_at", "proxy_exit_verified_epoch", "proxy",
                    "connection_mode", "outbound_paused", "outbound_pause_reason",
                    "last_proxy_error", "proxy_route_rotated_at"
                )
            }
            try:
                if proxy_route_mode(proxy) == "sticky_gateway":
                    per_session_rotation = str(
                        proxy.get("sticky_rotation_url_template", "") or ""
                    ).strip()
                    if per_session_rotation:
                        rotation_url = render_proxy_rotation_url(
                            proxy, account.get("proxy_route_session", "")
                        )
                        if not await asyncio.to_thread(trigger_ip_rotation, rotation_url):
                            raise RuntimeError("Провайдер не подтвердил ротацию Sticky-сессии")
                    self.auth.bind_account_proxy(
                        account, proxy.get("id"), required=True, force_new_session=True
                    )
                else:
                    rotation_url = str(proxy.get("rotation_url", "") or "").strip()
                    if not rotation_url:
                        raise RuntimeError("Для этого отдельного прокси не указан URL ротации")
                    if not await asyncio.to_thread(trigger_ip_rotation, rotation_url):
                        raise RuntimeError("Провайдер не подтвердил ротацию прокси")
                    self.auth._clear_account_proxy_identity(account)
                    account["proxy_route_rotated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

                identity = await self.auth.ensure_account_proxy_identity(
                    account, force=True, rotate_conflicts=True
                )
                proxy["last_rotation_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self.persist_config(create_snapshot=True)
                self.after(0, self.refresh_proxy_table)
                self.after(0, self.refresh_accounts)
                self.after(0, lambda: messagebox.showinfo(
                    "IP изменён",
                    f"Новый IP: {identity.get('ip')}\n"
                    f"GEO: {identity.get('country')} ({identity.get('country_code')})\n"
                    "Маршрут снова закреплён за этим аккаунтом."
                ))
            except Exception as exc:
                if proxy_route_mode(proxy) == "sticky_gateway":
                    account.update(old_route)
                    self.save_account_entry(account, refresh=False)
                self.after(0, self.refresh_proxy_table)
                self.after(0, lambda error=str(exc): messagebox.showerror(
                    "IP не изменён", error
                ))

        self._submit_unique_background(
            "_proxy_rotation_running", "смена IP аккаунта", _task()
        )

    def rotate_selected_proxy(self):
        if self.config_data.get("test_mode", False):
            return messagebox.showinfo("Тестовый режим", "Ротация прокси не выполняется в тестовом режиме.")
        if self._safe_mode_running or self.auth._ai_responder_running:
            return messagebox.showinfo(
                "Есть активные соединения",
                "Перед ротацией выключите автопилот и AI, чтобы не менять IP открытым Session."
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")
        sel = self.proxy_tree.selection()
        if not sel: return messagebox.showwarning("Внимание", "Выберите прокси из списка!")
        p_id = sel[0]
        proxy = next((p for p in self.config_data.get("proxies", []) if p["id"] == p_id), None)
        if not proxy or not proxy.get("rotation_url"): return messagebox.showwarning("Внимание", "Нет ссылки на ротацию!")
        active_sessions = self.auth.connected_proxy_sessions(p_id)
        if active_sessions:
            return messagebox.showwarning(
                "Ротация заблокирована",
                "Через этот прокси ещё подключены Session: " + ", ".join(active_sessions[:8])
            )
        sticky_minutes = self.auth._positive_int(proxy.get("sticky_minutes", 30), 30, 0)
        last_rotation = str(proxy.get("last_rotation_at", "") or "")
        if last_rotation and sticky_minutes:
            try:
                elapsed = time.time() - datetime.strptime(last_rotation, "%Y-%m-%d %H:%M:%S").timestamp()
                remaining_seconds = sticky_minutes * 60 - elapsed
            except (TypeError, ValueError):
                remaining_seconds = 0
            if remaining_seconds > 0:
                return messagebox.showwarning(
                    "Sticky-период активен",
                    f"Повторная ротация будет доступна примерно через {max(1, math.ceil(remaining_seconds / 60))} мин."
                )
        assigned_count = sum(1 for a in self.config_data.get("accounts", []) if a.get("proxy_id") == p_id)
        if assigned_count and proxy_route_mode(proxy) == "sticky_gateway":
            return messagebox.showwarning(
                "Используйте персональную ротацию",
                "У Sticky-шлюза нельзя менять общий IP сразу всем аккаунтам. "
                "Выберите нужный аккаунт и нажмите «Сменить IP аккаунта»."
            )
        if assigned_count and not messagebox.askyesno(
            "Подтверждение ротации",
            f"Этот мобильный прокси закреплён за {assigned_count} аккаунт(ами). "
            "Ротация одновременно изменит их внешний IP. Продолжить?"
        ):
            return
        
        async def _task():
            self.log(f"🔄 Запрос смены IP для {proxy['host']}...")
            rotated = await asyncio.to_thread(trigger_ip_rotation, proxy["rotation_url"])
            if rotated:
                now = time.time()
                proxy["last_rotation_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
                proxy["next_rotation_at"] = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(now + sticky_minutes * 60)
                )
                proxy["last_ip"] = ""
                proxy["last_country"] = ""
                proxy["observed_country_code"] = ""
                proxy["geo_verified"] = False
                proxy["geo_mismatch"] = False
                proxy["assignment_eligible"] = False
                proxy["status"] = "Ротирован"
                proxy["last_error"] = ""
                for account in self.proxy_assigned_accounts(p_id):
                    self.auth._clear_account_proxy_identity(account)
                    account["proxy_route_rotated_at"] = proxy["last_rotation_at"]
                    account["connection_mode"] = "proxy"
                self.proxy_event(proxy, "rotated", {"sticky_minutes": sticky_minutes})
                self.after(0, self.refresh_proxy_table)
                self.log(f"✅ Сервис прокси принял запрос ротации для {proxy['host']}")
            else:
                proxy["status"] = "Ошибка ротации"
                proxy["last_error"] = "Сервис ротации не подтвердил HTTP-запрос"
                self.proxy_event(proxy, "rotation_error")
                self.after(0, self.refresh_proxy_table)
                self.log(f"❌ Ошибка смены IP для {proxy['host']}")
        self._submit_unique_background(
            "_proxy_rotation_running", "ротация мобильного прокси", _task()
        )

    def change_selected_account_proxy(self):
        if self._safe_mode_running or self.auth._ai_responder_running:
            return self._open_prerequisite_window(
                title="🌐 Прокси аккаунта",
                heading="Автопилот ещё работает",
                message="Чтобы корректно переподключить Session, временно выключите автопилот и AI.",
                disabled_action_text="Сохранить подключение",
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return self._open_prerequisite_window(
                title="🌐 Прокси аккаунта",
                heading="Задача ещё выполняется",
                message=f"Сначала завершите: {blocking_task}.",
                disabled_action_text="Сохранить подключение",
            )
        selected = self.accounts_tree.selection()
        if not selected:
            return self._open_account_selection_prerequisite(
                title="🌐 Прокси аккаунта",
                heading="Аккаунт не выбран",
                message="Выберите один аккаунт, для которого нужно настроить постоянное подключение.",
                disabled_action_text="Сохранить подключение",
            )
        account = next(
            (item for item in self.config_data.get("accounts", []) if str(item.get("id")) == str(selected[0])),
            None
        )
        if not account:
            return self._open_account_selection_prerequisite(
                title="🌐 Прокси аккаунта",
                heading="Аккаунт больше не найден",
                message="Обновите выбор в таблице: запись могла быть удалена или список уже изменился.",
                disabled_action_text="Сохранить подключение",
            )

        current_proxy_id = str(account.get("proxy_id", ""))
        proxies = [
            proxy for proxy in self.config_data.get("proxies", [])
            if proxy.get("enabled", True) or str(proxy.get("id", "")) == current_proxy_id
        ]
        options = ["Прямое соединение"] + [
            (
                f"{proxy.get('name') or proxy.get('country', '')} | "
                f"{proxy.get('host')}:{proxy.get('port')} | "
                f"{len(self.proxy_assigned_accounts(proxy.get('id')))}/"
                f"{self.auth._positive_int(proxy.get('max_accounts', 1), 1, 1)}"
            )
            for proxy in proxies
        ]
        win = self._create_toplevel()
        win.title("🌐 Прокси аккаунта")
        self._size_dialog(win, width_ratio=0.50, height_ratio=0.42, max_width=820, max_height=470, min_width=700, min_height=360)
        win.transient(self)
        win.grab_set()
        ttk.Label(
            win,
            text=f"Аккаунт: {account.get('phone', '')}\nВыберите постоянное подключение:",
            wraplength=500
        ).pack(anchor="w", padx=18, pady=(16, 8))
        selected_proxy = tk.StringVar(value="Прямое соединение")
        for index, proxy in enumerate(proxies, start=1):
            if str(proxy.get("id", "")) == current_proxy_id:
                selected_proxy.set(options[index])
                break
        ttk.Combobox(
            win, textvariable=selected_proxy, values=options, state="readonly"
        ).pack(fill="x", padx=18, pady=5)
        proxy_required_var = tk.BooleanVar(value=bool(account.get("proxy_required", bool(account.get("proxy")))))
        ttk.Checkbutton(
            win,
            text="Запретить прямое подключение при ошибке или отсутствии прокси",
            variable=proxy_required_var
        ).pack(anchor="w", padx=18, pady=(8, 3))
        ttk.Label(
            win,
            text=(
                "Обычный прокси закрепляется только за одним аккаунтом. Sticky-шлюз создаёт "
                "персональный token и отдельный проверенный выходной IP для каждого аккаунта."
            ),
            wraplength=530
        ).pack(anchor="w", padx=18, pady=(3, 8))

        def apply_proxy():
            choice = selected_proxy.get()
            if choice == "Прямое соединение":
                if proxy_required_var.get():
                    return messagebox.showerror(
                        "Ошибка",
                        "Нельзя запретить прямое подключение и одновременно выбрать «Прямое соединение».",
                        parent=win
                    )
                self.auth.clear_account_proxy(account)
                proxy_string, proxy_id = "", ""
            else:
                try:
                    proxy = proxies[options.index(choice) - 1]
                except (ValueError, IndexError):
                    return messagebox.showerror("Ошибка", "Не удалось определить прокси.", parent=win)
                proxy_string = render_proxy_route(
                    proxy,
                    account.get("proxy_route_session") or "selectioncheck"
                ) or ""
                if not proxy_string or parse_proxy_universal(proxy_string) is None:
                    return messagebox.showerror("Ошибка", "Прокси имеет некорректные параметры.", parent=win)
                if self.config_data.get("proxy_require_verified_geo_for_assignment", True):
                    if not proxy.get("geo_verified") or proxy.get("geo_mismatch"):
                        return messagebox.showerror(
                            "GEO не подтверждено",
                            "Сначала проверьте фактический IP и GEO выбранного прокси.",
                            parent=win,
                        )
                proxy_id = str(proxy.get("id", ""))
                assigned_other = sum(
                    1 for item in self.proxy_assigned_accounts(proxy_id)
                    if str(item.get("id", "")) != str(account.get("id", ""))
                )
                max_accounts = self.auth._positive_int(proxy.get("max_accounts", 1), 1, 1)
                if assigned_other >= max_accounts:
                    return messagebox.showerror(
                        "Лимит назначений",
                        f"На этот прокси уже назначено {assigned_other}/{max_accounts} аккаунтов.",
                        parent=win
                    )
                try:
                    proxy_string, proxy_id = self.auth.bind_account_proxy(
                        account, proxy_id, required=bool(proxy_required_var.get())
                    )
                except (ValueError, RuntimeError) as exc:
                    return messagebox.showerror("Прокси не назначен", str(exc), parent=win)
            account["last_proxy_error"] = ""
            self.save_account_entry(account)
            self.audit_event(
                "account_proxy_changed", account,
                {"mode": account["connection_mode"], "proxy_id": proxy_id}
            )
            release_future = bg_worker.submit(
                self.auth.release_account_client(account["session"])
            )
            self._track_background_future(
                f"release_proxy_{account.get('id', uuid.uuid4().hex)}", release_future
            )
            self.refresh_proxy_table()
            win.destroy()

        ttk.Button(win, text="Сохранить", style="Accent.TButton", command=apply_proxy).pack(
            fill="x", padx=18, pady=12
        )

    def open_bulk_account_manager(self):
        accounts = self.selected_accounts()
        if not accounts:
            return self._open_account_selection_prerequisite(
                title="🗂️ Массовое управление",
                heading="Нет выбранных аккаунтов",
                message="Выберите в таблице один или несколько аккаунтов для массового изменения.",
                disabled_action_text="Применить изменения",
            )
        if self._safe_mode_running:
            return self._open_prerequisite_window(
                title="🗂️ Массовое управление",
                heading="Автопилот ещё работает",
                message="Остановите автопилот, чтобы применить массовые изменения метаданных.",
                disabled_action_text="Применить изменения",
            )
        win = self._create_toplevel()
        win.title(f"Массовое управление: {len(accounts)}")
        self._size_dialog(win, width_ratio=0.56, height_ratio=0.70, max_width=920, max_height=760, min_width=780, min_height=620)
        win.transient(self)
        win.grab_set()
        form = ttk.Frame(win, padding=18)
        form.pack(fill="both", expand=True)
        form.columnconfigure(1, weight=1)

        no_change = "— без изменений —"
        folder_by_label = {label: key for key, label in ACCOUNT_FOLDERS.items()}
        state_by_label = {label: key for key, label in ACCOUNT_STATES.items()}
        proxy_by_label = {
            f"{item.get('name') or item.get('host')} · {item.get('country')} · {item.get('status')}": item
            for item in self.config_data.get("proxies", [])
        }
        folder_var = tk.StringVar(value=no_change)
        state_var = tk.StringVar(value=no_change)
        proxy_var = tk.StringVar(value=no_change)
        fail_closed_var = tk.StringVar(value=no_change)
        tags_var = tk.StringVar(value="")

        rows = [
            ("Папка:", folder_var, [no_change] + list(folder_by_label)),
            ("Состояние оператора:", state_var, [no_change] + list(state_by_label)),
            ("Прокси:", proxy_var, [no_change, "— прямое соединение —"] + list(proxy_by_label)),
            ("Fail-closed:", fail_closed_var, [no_change, "Да", "Нет"]),
        ]
        for row, (label, variable, values) in enumerate(rows):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=6)
            ttk.Combobox(
                form, textvariable=variable, values=values, state="readonly", width=46,
            ).grid(row=row, column=1, sticky="ew", pady=6)
        ttk.Label(form, text="Добавить теги:").grid(row=4, column=0, sticky="w", pady=6)
        ttk.Entry(form, textvariable=tags_var).grid(row=4, column=1, sticky="ew", pady=6)
        ttk.Label(
            form, text="Через запятую; существующие теги сохраняются.",
        ).grid(row=5, column=1, sticky="w")
        ttk.Label(
            form,
            text=(
                "Прокси с непроверенным или несовпадающим GEO нельзя назначить, если включена "
                "строгая проверка. Состояния кроме «Активен» останавливают исходящие действия."
            ),
            wraplength=610,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 5))

        def apply_changes():
            target_proxy = proxy_by_label.get(proxy_var.get())
            if target_proxy:
                if not target_proxy.get("enabled", True):
                    return messagebox.showerror("Прокси выключен", "Выбранный прокси выключен.", parent=win)
                if self.config_data.get("proxy_require_verified_geo_for_assignment", True):
                    if not target_proxy.get("geo_verified") or target_proxy.get("geo_mismatch"):
                        return messagebox.showerror(
                            "Прокси не проверен",
                            "Сначала выполните проверку фактического IP и GEO этого прокси.",
                            parent=win,
                        )
                currently_assigned = len(self.proxy_assigned_accounts(target_proxy.get("id")))
                already_here = sum(
                    1 for account in accounts
                    if str(account.get("proxy_id")) == str(target_proxy.get("id"))
                )
                maximum = self.auth._positive_int(target_proxy.get("max_accounts", 1), 1, 1)
                if currently_assigned - already_here + len(accounts) > maximum:
                    return messagebox.showerror(
                        "Недостаточно мест",
                        f"Лимит прокси: {maximum}; после операции было бы "
                        f"{currently_assigned - already_here + len(accounts)}.",
                        parent=win,
                    )
            if fail_closed_var.get() == "Да":
                if proxy_var.get() == "— прямое соединение —":
                    return messagebox.showerror(
                        "Несовместимые настройки",
                        "Fail-closed нельзя совместить с прямым соединением.",
                        parent=win,
                    )
                if proxy_var.get() == no_change and any(not account.get("proxy_id") for account in accounts):
                    return messagebox.showerror(
                        "Нет прокси",
                        "У части выбранных аккаунтов нет прокси. Сначала выберите прокси.",
                        parent=win,
                    )
            added_tags = {
                tag.strip()[:40] for tag in tags_var.get().split(",") if tag.strip()
            }
            for account in accounts:
                changed_fields = []
                if folder_var.get() != no_change:
                    account["folder"] = folder_by_label[folder_var.get()]
                    changed_fields.append("folder")
                if state_var.get() != no_change:
                    account["operator_state"] = state_by_label[state_var.get()]
                    changed_fields.append("operator_state")
                if proxy_var.get() != no_change:
                    if target_proxy:
                        try:
                            self.auth.bind_account_proxy(
                                account,
                                target_proxy.get("id", ""),
                                required=(
                                    fail_closed_var.get() != "Нет"
                                    if fail_closed_var.get() != no_change
                                    else True
                                ),
                            )
                        except (ValueError, RuntimeError) as exc:
                            return messagebox.showerror(
                                "Прокси не назначен", str(exc), parent=win
                            )
                    else:
                        self.auth.clear_account_proxy(account)
                        if fail_closed_var.get() == no_change:
                            account["proxy_required"] = False
                    account["proxy_assignment_done"] = True
                    changed_fields.append("proxy")
                    release_future = bg_worker.submit(
                        self.auth.release_account_client(account.get("session", ""))
                    )
                    self._track_background_future(
                        f"release_bulk_{account.get('id', uuid.uuid4().hex)}", release_future
                    )
                if fail_closed_var.get() != no_change:
                    account["proxy_required"] = fail_closed_var.get() == "Да"
                    changed_fields.append("proxy_required")
                if added_tags:
                    account["tags"] = sorted(set(account.get("tags", [])) | added_tags)
                    changed_fields.append("tags")
                if account.get("operator_state") != "active" and account.get("folder") == "active":
                    account["folder"] = (
                        "permanent_restricted" if account.get("operator_state") == "banned"
                        else "temporary_restricted"
                    )
                self.update_account_lifecycle(account)
                self.audit_event(
                    "account_bulk_metadata_changed", account,
                    {"fields": sorted(set(changed_fields))},
                )
            self.persist_config(create_snapshot=True)
            self.refresh_accounts()
            self.refresh_proxy_table()
            win.destroy()

        ttk.Button(
            form, text=f"Применить к {len(accounts)} аккаунтам",
            style="Accent.TButton", command=apply_changes,
        ).grid(row=7, column=0, columnspan=2, sticky="ew", pady=(14, 0))

    def show_selected_account_history(self):
        accounts = self.selected_accounts()
        account = accounts[0] if len(accounts) == 1 else None
        events = (
            self.account_events(account.get("id", ""), limit=500)
            if account else []
        )
        win = self._create_toplevel()
        win.title(
            f"История: {account.get('phone') or account.get('session')}"
            if account else "🕘 История аккаунта"
        )
        self._size_dialog(win, width_ratio=0.76, height_ratio=0.72, max_width=1260, max_height=820, min_width=980, min_height=620)
        win.transient(self)
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        if account is None:
            ttk.Label(
                frame,
                text=(
                    "Выберите ровно один аккаунт в основной таблице. После выбора это окно "
                    "покажет до 500 последних событий."
                ),
                wraplength=930,
                style="Section.TLabel",
            ).pack(fill="x", pady=(0, 10))
        tree = ttk.Treeview(frame, columns=("time", "event", "details"), show="headings")
        tree.heading("time", text="Время")
        tree.heading("event", text="Событие")
        tree.heading("details", text="Детали")
        tree.column("time", width=165, stretch=False)
        tree.column("event", width=230, stretch=False)
        tree.column("details", width=540)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        for item in events:
            tree.insert("", "end", values=(
                item.get("timestamp", ""), item.get("event_type", ""),
                json.dumps(item.get("details", {}), ensure_ascii=False),
            ))
        if account is None:
            tree.insert("", "end", values=(
                "—", "Аккаунт не выбран", "Выберите ровно одну строку в основной таблице"
            ))
        elif not events:
            tree.insert("", "end", values=("—", "История пока пуста", "Новые события сохраняются в SQLite"))

    def _account_by_id(self, account_id):
        account_id = str(account_id or "")
        return next(
            (
                account
                for account in self.config_data.get("accounts", [])
                if str(account.get("id", "")) == account_id
            ),
            None,
        )

    def _select_account_in_main_table(self, account_id):
        account_id = str(account_id or "")
        if not account_id:
            return
        try:
            if self.accounts_tree.exists(account_id):
                self.accounts_tree.selection_set(account_id)
                self.accounts_tree.see(account_id)
                self._show_selected_account_summary()
        except tk.TclError:
            pass

    def open_account_card(self, account=None):
        if account is None:
            selected = self.selected_accounts()
            if len(selected) != 1:
                return messagebox.showinfo("Карточка аккаунта", "Выберите один аккаунт.", parent=self)
            account = selected[0]

        account_id = str(account.get("id", "") or "")
        phone = str(account.get("phone") or account.get("session") or account_id)
        old = self._account_card_window
        if old is not None:
            try:
                if old.winfo_exists(): old.destroy()
            except tk.TclError:
                pass

        win = self._create_toplevel(); self._account_card_window = win
        win.title(f"Карточка аккаунта — {phone}")
        self._size_dialog(win, width_ratio=0.82, height_ratio=0.84, max_width=1320, max_height=980, min_width=760, min_height=560)

        header=ttk.Frame(win,padding=(12,10)); header.pack(fill="x")
        ttk.Label(header,text=phone,style="Section.TLabel").pack(side="left")
        ttk.Label(header,text=f"  ·  {account.get('status','—')}").pack(side="left")
        ttk.Label(header,text=f"  ·  Health {account.get('health_score',0)}").pack(side="left")

        notebook=ttk.Notebook(win); notebook.pack(fill="both",expand=True,padx=12,pady=(0,12))
        def text_tab(title,content):
            frame=ttk.Frame(notebook,padding=10); notebook.add(frame,text=title)
            text=self._create_themed_text(frame,height=20,wrap="word",state="normal"); text.pack(fill="both",expand=True)
            text.insert("1.0",content); text.configure(state="disabled"); return frame

        proxy=self.auth.proxy_by_id(account.get("proxy_id"))
        profile=account.get("client_profile") if isinstance(account.get("client_profile"),dict) else {}
        overview=[
            f"Телефон: {account.get('phone','—')}",
            f"Telegram ID: {account.get('telegram_user_id','—')}",
            f"Username: @{str(account.get('username','')).lstrip('@')}" if account.get('username') else "Username: —",
            f"Имя / ФИО: {account.get('name') or account.get('telegram_name') or '—'}",
            f"Страна: {account.get('country','—')}", f"Session: {account.get('session','—')}",
            f"Папка: {ACCOUNT_FOLDERS.get(account.get('folder'),account.get('folder','—'))}",
            f"Состояние: {ACCOUNT_STATES.get(account.get('operator_state'),account.get('operator_state','—'))}",
            f"Статус: {account.get('status','—')}", f"Health: {account.get('health_score',0)} · {account.get('health_label','—')}",
            f"Этап: {self.lifecycle_label(account.get('lifecycle_stage'))}",
            f"Следующий шаг: {self.lifecycle_progress_text(account)}",
            f"2FA: {'есть' if account.get('twoFA') else 'нет / неизвестно'}",
            f"BIO: {account.get('bio') or account.get('profile_bio') or '—'}",
            f"Аватар: {'есть' if account.get('profile_has_avatar') else 'нет / неизвестно'}",
            f"Устройство: {profile.get('device_model') or account.get('device_info') or '—'}",
            f"Клиент: {profile.get('app_version') or profile.get('name') or '—'}",
            f"Экспорт: {self.account_export_label(account)}",
            f"Добавлен: {account.get('added_at') or account.get('created_at') or '—'}",
            f"Теги: {', '.join(map(str,account.get('tags',[]))) or '—'}",
        ]
        text_tab("Обзор","\n".join(overview))

        scheduler_id=scheduler_account_id(account)
        tasks=self.autopilot_scheduler.active_tasks(scheduler_id)
        runtime_status=self._autopilot_account_runtime_status(scheduler_id)
        automation=[f"Текущая активность: {runtime_status or 'нет'}",f"Следующий шаг: {self.lifecycle_progress_text(account)}",""]
        for task in tasks:
            automation.append(f"{task.kind} · {task.label}\n  статус: {task.status} · время: {task.scheduled_at} · попыток: {task.attempts}")
        if not tasks: automation.append("Активных задач в расписании сейчас нет.")
        text_tab("Автопилот","\n\n".join(automation))

        proxy_lines=[
            f"Назначенный proxy: {(proxy or {}).get('name') or (proxy or {}).get('host') or 'Прямое соединение'}",
            f"Proxy ID: {account.get('proxy_id') or '—'}", f"Маршрут: {account.get('proxy','—')}",
            f"Режим подключения: {account.get('connection_mode','—')}", f"Статус маршрута: {account.get('proxy_route_status','—')}",
            f"Выходной IP: {account.get('proxy_exit_ip','—')}", f"Выходное GEO: {account.get('proxy_exit_country','—')} {account.get('proxy_exit_region','')}",
            f"Проверен: {account.get('proxy_exit_verified_at','—')}", f"Последняя ошибка: {account.get('last_proxy_error') or account.get('proxy_route_error') or '—'}",
        ]
        if proxy:
            proxy_lines += ["",f"Статус общего proxy: {proxy.get('status','—')}",f"Последний IP proxy: {proxy.get('last_ip','—')}",f"Последняя проверка: {proxy.get('last_check_at','—')}",f"Задержка: {proxy.get('last_latency_ms','—')} ms",f"Max parallel: {proxy.get('max_parallel',1)}",f"Назначено аккаунтов: {len(self.proxy_assigned_accounts(proxy.get('id')))}"]
        text_tab("Proxy","\n".join(proxy_lines))

        try: memberships=self.group_join_queue.membership_targets_for_account(scheduler_id)
        except Exception: memberships=[]
        groups=[]
        for item in memberships:
            groups.append(f"{item.get('display') or item.get('target_key') or 'Группа'}\n  join: {item.get('joined_at') or item.get('last_success_at') or '—'}\n  последнее чтение: {item.get('read_last_success_at') or item.get('last_read_at') or '—'} · message_id: {item.get('read_last_message_id') or '—'}")
        text_tab("Группы","\n\n".join(groups) if groups else "Подтверждённых групп пока нет.")

        queue_id=contact_queue_account_id(account)
        ops=[op for op in self.contact_queue.state.operations if str(op.account_id)==str(queue_id)] if queue_id else []
        contacts=[]
        for op in ops[-200:]:
            contacts.append(f"{op.contact_id} · {getattr(op.status,'value',op.status)} · попыток {op.attempts}\n  ошибка: {op.error or '—'}")
        text_tab("Контакты","\n\n".join(contacts) if contacts else "Операций контактной очереди пока нет.")

        events=self.account_events(account_id,limit=200)
        history=[]
        for item in events:
            details=json.dumps(item.get('details',{}),ensure_ascii=False)
            history.append(f"{item.get('timestamp','')} · {item.get('event_type','')}\n  {details}")
        text_tab("История","\n\n".join(history) if history else "История событий пока пуста.")

        issues=[item for item in self._collect_runtime_problems() if str(item.get('account_id',''))==account_id or phone in str(item.get('title',''))]
        issue_text="\n\n".join(f"{item['severity'].upper()} · {item['source']}\n{item['title']}\n{item['details']}" for item in issues) or "Активных проблем по этому аккаунту сейчас нет."
        text_tab("Проблемы",issue_text)

        buttons=ttk.Frame(win,padding=(12,0,12,12)); buttons.pack(fill="x")
        ttk.Button(buttons,text="🩺 Проверить здоровье",command=self.check_selected_account_health).pack(side="left",padx=(0,6))
        ttk.Button(buttons,text="История событий",command=self.show_selected_account_history).pack(side="left",padx=6)
        ttk.Button(buttons,text="🌐 Сменить proxy",command=self.change_selected_account_proxy).pack(side="left",padx=6)
        ttk.Button(buttons,text="Закрыть",command=win.destroy).pack(side="right")
        self._select_account_in_main_table(account_id)

    def _global_search_rows(self, query):
        query = str(query or "").strip().casefold()
        rows = []
        if not query:
            return rows

        for account in self.config_data.get("accounts", []):
            haystack = " ".join(
                str(value)
                for value in (
                    account.get("phone", ""),
                    account.get("username", ""),
                    account.get("name", ""),
                    account.get("telegram_name", ""),
                    account.get("telegram_user_id", ""),
                    account.get("country", ""),
                    account.get("session", ""),
                    account.get("status", ""),
                )
            ).casefold()
            if query in haystack:
                rows.append({
                    "type": "Аккаунт",
                    "name": str(account.get("phone") or account.get("session") or account.get("id")),
                    "details": f"{account.get('username') or '—'} · {account.get('status') or '—'} · {account.get('country') or '—'}",
                    "key": str(account.get("id", "")),
                })

        for proxy in self.config_data.get("proxies", []):
            haystack = " ".join(
                str(value)
                for value in (
                    proxy.get("name", ""),
                    proxy.get("host", ""),
                    proxy.get("country", ""),
                    proxy.get("status", ""),
                    proxy.get("id", ""),
                )
            ).casefold()
            if query in haystack:
                rows.append({
                    "type": "Прокси",
                    "name": str(proxy.get("name") or proxy.get("host") or proxy.get("id")),
                    "details": f"{proxy.get('country') or '—'} · {proxy.get('status') or '—'}",
                    "key": str(proxy.get("id", "")),
                })

        for task in self.autopilot_scheduler.active_tasks():
            haystack = " ".join(
                str(value)
                for value in (
                    task.label,
                    task.kind,
                    task.account_id,
                    task.metadata.get("phone", ""),
                    task.status,
                )
            ).casefold()
            if query in haystack:
                rows.append({
                    "type": "Задача",
                    "name": str(task.label),
                    "details": f"{task.status} · {task.scheduled_at}",
                    "key": str(task.task_id),
                })

        for target in self.group_join_queue.target_inputs():
            if query in str(target).casefold():
                rows.append({
                    "type": "Группа",
                    "name": str(target),
                    "details": "Цель очереди групп",
                    "key": str(target),
                })

        return rows[:500]

    def _close_unified_search_popup(self):
        popup = self._unified_search_popup
        self._unified_search_popup = None
        self._unified_search_tree = None
        self._unified_search_payload = {}
        if popup is not None:
            try:
                if popup.winfo_exists():
                    popup.destroy()
            except tk.TclError:
                pass

    def _clear_unified_search(self):
        self.search_var.set("")
        self._close_unified_search_popup()
        self._reset_account_page()
        try:
            self.account_search_entry.focus_set()
        except (AttributeError, tk.TclError):
            pass

    def _schedule_unified_search_refresh(self, _event=None):
        self._schedule_account_filter_refresh()
        if self._unified_search_after_id is not None:
            try:
                self.after_cancel(self._unified_search_after_id)
            except tk.TclError:
                pass
        self._unified_search_after_id = self.after(
            170, self._refresh_unified_search_popup
        )

    def _activate_unified_search_item(self, item):
        if not item:
            return
        self._close_unified_search_popup()
        item_type = item.get("type")
        key = item.get("key")
        if item_type == "Аккаунт":
            account = self._account_by_id(key)
            if account:
                self._select_account_in_main_table(key)
                self.open_account_card(account)
        elif item_type == "Прокси":
            try:
                if self.proxy_tree.exists(key):
                    self.proxy_tree.selection_set(key)
                    self.proxy_tree.see(key)
                    self.proxy_tree.focus(key)
            except tk.TclError:
                pass
        elif item_type == "Задача":
            self.open_autopilot_dashboard()
        elif item_type == "Группа":
            self.open_settings_hub(initial_tab="advanced")

    def _activate_first_unified_search_result(self, _event=None):
        tree = self._unified_search_tree
        if tree is None:
            return
        try:
            selected = tree.selection()
            iid = selected[0] if selected else tree.get_children()[0]
        except (tk.TclError, IndexError):
            return
        self._activate_unified_search_item(
            self._unified_search_payload.get(iid)
        )

    def _refresh_unified_search_popup(self):
        self._unified_search_after_id = None
        query = self.search_var.get().strip()
        if len(query) < 2:
            self._close_unified_search_popup()
            return

        rows = self._global_search_rows(query)
        if not rows:
            self._close_unified_search_popup()
            return

        # Keep the popup compact: the account table below remains filtered,
        # while this list exposes proxy/group/task matches from the same field.
        rows = rows[:8]
        popup = self._unified_search_popup
        if popup is None:
            popup = tk.Toplevel(self)
            popup.withdraw()
            popup.overrideredirect(True)
            try:
                popup.transient(self)
            except tk.TclError:
                pass
            shell = ttk.Frame(popup, padding=1, style="Panel.TFrame")
            shell.pack(fill="both", expand=True)
            tree = ttk.Treeview(
                shell,
                columns=("type", "name", "details"),
                show="headings",
                height=8,
                selectmode="browse",
            )
            for col, title, width in (
                ("type", "Тип", 85),
                ("name", "Результат", 215),
                ("details", "Подробности", 360),
            ):
                tree.heading(col, text=title)
                tree.column(col, width=width, minwidth=60)
            tree.pack(fill="both", expand=True)
            tree.bind(
                "<Double-1>",
                lambda _e: self._activate_first_unified_search_result(),
            )
            tree.bind(
                "<Return>",
                lambda _e: self._activate_first_unified_search_result(),
            )
            self._unified_search_popup = popup
            self._unified_search_tree = tree
        else:
            tree = self._unified_search_tree

        self._unified_search_payload = {}
        try:
            for iid in tree.get_children():
                tree.delete(iid)
            for index, item in enumerate(rows):
                iid = f"unified-{index}"
                self._unified_search_payload[iid] = item
                tree.insert(
                    "", "end", iid=iid,
                    values=(
                        item.get("type", ""),
                        item.get("name", ""),
                        item.get("details", ""),
                    ),
                )
            first = tree.get_children()
            if first:
                tree.selection_set(first[0])

            entry = self.account_search_entry
            self.update_idletasks()
            x = int(entry.winfo_rootx())
            y = int(entry.winfo_rooty() + entry.winfo_height() + 3)
            left, top, right, bottom = self._usable_monitor_rect(
                self._monitor_workarea_for_point(x, y)
            )
            width = min(700, max(520, int(entry.winfo_width()) + 220))
            height = min(330, 36 + len(rows) * 34)
            x = min(max(x, left), max(left, right - width))
            y = min(max(y, top), max(top, bottom - height))
            popup.geometry(self._format_geometry(width, height, x, y))
            popup.deiconify()
            popup.lift()
        except tk.TclError:
            self._close_unified_search_popup()

    def open_global_search(self):
        """Legacy shortcut: the main account search field is now universal."""
        try:
            self.deiconify()
            self.lift()
            self.account_search_entry.focus_set()
            self.account_search_entry.icursor("end")
            if self.search_var.get().strip():
                self._schedule_unified_search_refresh()
        except (AttributeError, tk.TclError):
            pass

    def open_settings_hub(self, initial_tab=None):
        started = time.perf_counter()
        existing = getattr(self, "_settings_hub", None)
        try:
            exists = existing is not None and existing.winfo_exists()
        except tk.TclError:
            exists = False
        if exists:
            existing.deiconify()
            existing.lift()
            try: existing.focus_force()
            except tk.TclError: pass
            notebook = getattr(self, "_settings_hub_notebook", None)
            if notebook is not None:
                try:
                    if initial_tab == "autopilot": notebook.select(0)
                    elif initial_tab == "contacts": notebook.select(2)
                    elif initial_tab == "advanced": notebook.select(8)
                    elif initial_tab == "sheets": notebook.select(10)
                    elif initial_tab == "updates": notebook.select(11)
                    elif initial_tab is None:
                        saved_index = int(self.config_data.get("ui_settings_tab", 0) or 0)
                        tabs = notebook.tabs()
                        if 0 <= saved_index < len(tabs):
                            notebook.select(tabs[saved_index])
                except tk.TclError: pass
            self._ui_perf_end("settings:cached_open", started)
            return existing
        win = self._create_toplevel()
        self._settings_hub = win
        self._settings_hub_ready = False
        win.title("Настройки программы")
        self._size_dialog(win, width_ratio=0.94, height_ratio=0.92, max_width=1580, max_height=1040, min_width=1120, min_height=800)
        win.transient(self)
        loading = ttk.Label(win, text="⚙ Загрузка настроек…", font=("Segoe UI", 12, "bold"))
        loading.place(relx=0.5, rely=0.5, anchor="center")
        win.protocol("WM_DELETE_WINDOW", win.withdraw)
        win.deiconify(); win.lift()
        try: win.focus_force()
        except tk.TclError: pass
        def _build_settings_contents():
            build_started = time.perf_counter()
            try:
                if not win.winfo_exists():
                    self._settings_hub_build_after_id = None
                    return
            except tk.TclError:
                self._settings_hub_build_after_id = None
                return
            notebook = ttk.Notebook(win)
            notebook.pack(fill="both", expand=True, padx=10, pady=10)

            def make_scrollable_tab(title):
                holder = ttk.Frame(notebook)
                notebook.add(holder, text=title)
                colors = self._theme_colors()
                holder.rowconfigure(0, weight=1)
                holder.columnconfigure(0, weight=1)

                canvas = tk.Canvas(holder, highlightthickness=0, bd=0, bg=colors["bg"])
                scrollbar = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
                canvas.configure(yscrollcommand=scrollbar.set)
                canvas.grid(row=0, column=0, sticky="nsew")
                # Do not reserve an empty scrollbar column for short pages.
                scrollbar.grid(row=0, column=1, sticky="ns")
                scrollbar.grid_remove()

                inner = ttk.Frame(canvas, padding=15)
                window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
                canvas._mousewheel_enabled = False
                scroll_state = {"visible": False, "after_id": None}

                def update_scroll_state():
                    scroll_state["after_id"] = None
                    try:
                        if not canvas.winfo_exists():
                            return
                        canvas.configure(scrollregion=canvas.bbox("all"))
                        viewport_height = max(1, canvas.winfo_height())
                        content_height = max(1, inner.winfo_reqheight())
                        needs_scroll = content_height > viewport_height + 4
                        canvas._mousewheel_enabled = needs_scroll
                        if needs_scroll and not scroll_state["visible"]:
                            scrollbar.grid()
                            scroll_state["visible"] = True
                        elif not needs_scroll and scroll_state["visible"]:
                            scrollbar.grid_remove()
                            scroll_state["visible"] = False
                            canvas.yview_moveto(0.0)
                        elif not needs_scroll:
                            canvas.yview_moveto(0.0)
                    except tk.TclError:
                        return

                def schedule_scroll_state(_event=None):
                    try:
                        pending = scroll_state.get("after_id")
                        if pending:
                            canvas.after_cancel(pending)
                        scroll_state["after_id"] = canvas.after_idle(update_scroll_state)
                    except tk.TclError:
                        pass

                def on_canvas_configure(event):
                    try:
                        canvas.itemconfigure(window_id, width=max(1, event.width))
                    except tk.TclError:
                        pass
                    schedule_scroll_state()

                inner.bind("<Configure>", schedule_scroll_state, add="+")
                canvas.bind("<Configure>", on_canvas_configure, add="+")
                holder.bind("<Map>", schedule_scroll_state, add="+")
                notebook.bind("<<NotebookTabChanged>>", schedule_scroll_state, add="+")
                self._register_mousewheel_target(holder, canvas)
                self._register_mousewheel_target(inner, canvas)
                self._register_mousewheel_target(canvas)
                return inner

            def section(parent, title):
                frame = ttk.LabelFrame(parent, text=title, padding=12)
                frame.pack(fill="x", pady=(0, 10))
                frame.columnconfigure(0, weight=1)
                return frame

            def entry_row(parent, row, label, variable, recommendation, width=16, show=None):
                ttk.Label(parent, text=label, wraplength=390).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=5)
                ttk.Entry(parent, textvariable=variable, width=width, show=show).grid(row=row, column=1, sticky="ew", pady=5)
                ttk.Label(parent, text=f"Рекомендуется: {recommendation}", wraplength=220).grid(
                    row=row, column=2, sticky="w", padx=(12, 0), pady=5
                )

            tab_run = make_scrollable_tab("🚀 Автопилот")
            tab_stages = make_scrollable_tab("🧭 Этапы")
            tab_contacts = make_scrollable_tab("👥 Контакты")
            tab_proxy_policy = make_scrollable_tab("🌐 Прокси")
            tab_health = make_scrollable_tab("🩺 Проверки")
            tab_reliability = make_scrollable_tab("🛡️ Надёжность")
            tab_ai = make_scrollable_tab("🤖 AI")
            tab_access = make_scrollable_tab("🔐 Доступ")
            tab_advanced = make_scrollable_tab("🧩 Расширенные")
            tab_ui = make_scrollable_tab("🎨 Интерфейс")
            tab_sheets = make_scrollable_tab("📊 Таблицы")
            tab_updates = make_scrollable_tab("⬆️ Обновления")

            updates_main = section(tab_updates, "Обновление программы")
            settings_update_version_var = tk.StringVar(value="")
            settings_update_rollback_var = tk.StringVar(value="")
            ttk.Label(
                updates_main,
                textvariable=settings_update_version_var,
                style="Section.TLabel",
            ).pack(anchor="w")
            ttk.Label(
                updates_main,
                textvariable=settings_update_rollback_var,
            ).pack(anchor="w", pady=(4, 8))

            update_table_frame = ttk.Frame(updates_main)
            update_table_frame.pack(fill="both", expand=True, pady=(4, 8))
            update_table_frame.columnconfigure(0, weight=1)
            update_table_frame.rowconfigure(0, weight=1)
            settings_update_tree = ttk.Treeview(
                update_table_frame,
                columns=("type", "name", "time"),
                show="headings",
                height=11,
            )
            for col, title, width in (
                ("type", "Тип", 150),
                ("name", "Пакет / действие", 560),
                ("time", "Время", 175),
            ):
                settings_update_tree.heading(col, text=title)
                settings_update_tree.column(col, width=width, minwidth=80)
            update_scroll = ttk.Scrollbar(
                update_table_frame,
                orient="vertical",
                command=settings_update_tree.yview,
            )
            settings_update_tree.configure(yscrollcommand=update_scroll.set)
            settings_update_tree.grid(row=0, column=0, sticky="nsew")
            update_scroll.grid(row=0, column=1, sticky="ns")

            def refresh_settings_updates():
                settings_update_version_var.set(
                    f"Текущая версия: {updater_current_version(BASE_DIR)}"
                )
                info = last_rollback_info(BASE_DIR)
                settings_update_rollback_var.set(
                    f"Доступен откат на: {info.get('previous_version') or 'предыдущую версию'}"
                    if info.get("available")
                    else "Сохранённого отката сейчас нет"
                )
                for iid in settings_update_tree.get_children():
                    settings_update_tree.delete(iid)
                for idx, row in enumerate(self._update_center_rows()):
                    settings_update_tree.insert(
                        "", "end",
                        iid=f"settings-update-{idx}",
                        values=row,
                    )

            def rollback_from_settings():
                info = last_rollback_info(BASE_DIR)
                if not info.get("available"):
                    return messagebox.showinfo(
                        "Откат",
                        "Сохранённой предыдущей версии нет.",
                        parent=win,
                    )
                if not messagebox.askyesno(
                    "Откат версии",
                    (
                        f"Откатить программу на "
                        f"{info.get('previous_version') or 'предыдущую версию'}?\n\n"
                        "Текущее состояние будет сохранено, после чего программа перезапустится."
                    ),
                    parent=win,
                ):
                    return
                self._create_state_snapshot(
                    "before_rollback", silent=True
                )
                schedule_last_rollback(BASE_DIR)
                try:
                    self._launch_restart_helper()
                except Exception as exc:
                    return messagebox.showerror(
                        "Откат", str(exc), parent=win
                    )
                self.on_close(force_exit=True)

            updates_buttons = ttk.Frame(updates_main)
            updates_buttons.pack(fill="x", pady=(2, 0))
            ttk.Button(
                updates_buttons,
                text="🔄 Обновить список",
                command=refresh_settings_updates,
            ).pack(side="left")
            ttk.Button(
                updates_buttons,
                text="🧩 Применить ZIP безопасно",
                command=self.prepare_graceful_update_restart,
            ).pack(side="left", padx=8)
            ttk.Button(
                updates_buttons,
                text="↩ Откатить последнюю версию",
                command=rollback_from_settings,
            ).pack(side="left", padx=8)

            ttk.Label(
                updates_main,
                text=(
                    "Update-ZIP кладётся в папку UPDATE без распаковки. "
                    "Безопасное применение сначала завершает текущие операции, сохраняет состояние, "
                    "затем Launcher устанавливает пакет и снова запускает программу."
                ),
                wraplength=760,
            ).pack(anchor="w", pady=(9, 0))
            refresh_settings_updates()

            access_frame = section(tab_access, "Пароль запуска программы")
            app_lock_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("app_lock_enabled", True)))
            app_lock_new_var = tk.StringVar()
            app_lock_confirm_var = tk.StringVar()
            ttk.Checkbutton(
                access_frame,
                text="Требовать пароль перед открытием программы",
                variable=app_lock_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
            entry_row(access_frame, 1, "Новый пароль", app_lock_new_var, "оставьте пустым, чтобы не менять", show="*")
            entry_row(access_frame, 2, "Повторите новый пароль", app_lock_confirm_var, "должен совпадать", show="*")
            ttk.Label(
                access_frame,
                text=(
                    f"По умолчанию пароль: {APP_LOCK_DEFAULT_PASSWORD}. Для смены введите новый пароль дважды и сохраните настройки. "
                    "Открытый пароль в config.json не записывается: сохраняются только PBKDF2-хэш и случайная соль. "
                    "Кнопка «Подставить рекомендуемые» пароль не сбрасывает."
                ),
                wraplength=750,
            ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 2))

            run_main = section(tab_run, "Рабочее окно")
            autopilot_window_start_var = tk.StringVar(value=str(self.config_data.get("autopilot_window_start", "12:00") or "12:00"))
            autopilot_window_end_var = tk.StringVar(value=str(self.config_data.get("autopilot_window_end", "20:00") or "20:00"))
            entry_row(run_main, 0, "Рабочее окно: с (ЧЧ:ММ)", autopilot_window_start_var, "12:00")
            entry_row(run_main, 1, "Рабочее окно: до (ЧЧ:ММ)", autopilot_window_end_var, "20:00")
            ttk.Label(
                run_main,
                text=(
                    "Автопилот назначает каждой задаче аккаунта собственное время внутри этого окна. "
                    "Расписание сохраняется после перезапуска. Тонкие параметры планировщика и общей "
                    "параллельности при необходимости доступны во вкладке «🧩 Расширенные»."
                ),
                wraplength=760,
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 2))

            run_start = section(tab_run, "Что включается вместе с Автопилотом")
            auto_ai_var = tk.BooleanVar(value=bool(self.config_data.get("safe_mode_auto_ai", True)))
            contact_autorun_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("contact_queue_autorun_enabled", False))
            )
            session_guard_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("session_guard_enabled", True))
            )
            session_guard_days_var = tk.StringVar(
                value=str(self.config_data.get("session_guard_delay_days", 3))
            )
            session_guard_watch_interval_var = tk.StringVar(
                value=str(self.config_data.get("session_guard_check_interval_hours", 12))
            )
            session_guard_protected_interval_var = tk.StringVar(
                value=str(self.config_data.get("session_guard_protected_check_interval_minutes", 15))
            )
            session_guard_error_retry_var = tk.StringVar(
                value=str(self.config_data.get("session_guard_error_retry_minutes", 30))
            )
            session_guard_prompt_cooldown_var = tk.StringVar(
                value=str(self.config_data.get("session_guard_auto_prompt_cooldown_hours", 6))
            )
            session_guard_pause_var = tk.BooleanVar(
                value=bool(self.config_data.get("session_guard_pause_on_risk", True))
            )
            session_guard_auto_prompt_var = tk.BooleanVar(
                value=bool(self.config_data.get("session_guard_auto_prompt", True))
            )
            test_mode_var = tk.BooleanVar(value=bool(self.config_data.get("test_mode", False)))
            ttk.Checkbutton(run_start, text="AI-ответчик вместе с Автопилотом (обязателен для этапа общения)", variable=auto_ai_var).pack(anchor="w", pady=3)
            ttk.Checkbutton(
                run_start,
                text="🛡 Session Guard: автоматически контролировать активные Telegram-сессии у всех аккаунтов",
                variable=session_guard_enabled_var,
            ).pack(anchor="w", pady=3)
            guard_row = ttk.Frame(run_start)
            guard_row.pack(fill="x", pady=(1, 3))
            ttk.Label(guard_row, text="Контроль старых сессий через, дней:").pack(side="left", padx=(22, 8))
            ttk.Entry(guard_row, textvariable=session_guard_days_var, width=7).pack(side="left")
            ttk.Checkbutton(
                guard_row,
                text="ставить исходящие действия на паузу при риске",
                variable=session_guard_pause_var,
            ).pack(side="left", padx=(12, 0))
            guard_timers = ttk.Frame(run_start)
            guard_timers.pack(fill="x", padx=(22, 0), pady=(1, 3))
            ttk.Label(guard_timers, text="Проверка до контрольного срока, часов:").pack(side="left")
            ttk.Entry(guard_timers, textvariable=session_guard_watch_interval_var, width=7).pack(side="left", padx=(6, 14))
            ttk.Label(guard_timers, text="после защиты/риска, минут:").pack(side="left")
            ttk.Entry(guard_timers, textvariable=session_guard_protected_interval_var, width=7).pack(side="left", padx=(6, 14))
            guard_timers2 = ttk.Frame(run_start)
            guard_timers2.pack(fill="x", padx=(22, 0), pady=(1, 3))
            ttk.Label(guard_timers2, text="Повтор после ошибки, минут:").pack(side="left")
            ttk.Entry(guard_timers2, textvariable=session_guard_error_retry_var, width=7).pack(side="left", padx=(6, 14))
            ttk.Label(guard_timers2, text="Повтор общего окна риска, часов:").pack(side="left")
            ttk.Entry(guard_timers2, textvariable=session_guard_prompt_cooldown_var, width=7).pack(side="left", padx=(6, 0))
            ttk.Checkbutton(
                run_start,
                text="🛡 При риске автоматически открыть одно общее подтверждение для всей пачки",
                variable=session_guard_auto_prompt_var,
            ).pack(anchor="w", padx=(22, 0), pady=(1, 3))
            ttk.Checkbutton(
                run_start,
                text="Очередь контактов работает по расписанию Автопилота",
                variable=contact_autorun_enabled_var,
            ).pack(anchor="w", pady=3)
            ttk.Checkbutton(
                run_start,
                text="Тестовый режим: считать этапы и расписание, но не менять Telegram",
                variable=test_mode_var,
            ).pack(anchor="w", pady=3)
            ttk.Label(
                run_start,
                text=(
                    "Все параметры очереди контактов собраны в общей вкладке «👥 Контакты»: цели, дневной диапазон, "
                    "паузы, возраст старта, попытки, требование 2FA и GEO-фильтр."
                ),
                wraplength=760,
            ).pack(anchor="w", pady=(6, 2))

            ttk.Label(
                tab_run,
                text=(
                    "Одна кнопка запускает единый планировщик. Оформление, 2FA, контакты, presence, Session Guard, AI-общение и вступление в группы "
                    "получают индивидуальное время для аккаунтов/пар. Session Guard сначала фиксирует текущие авторизации, "
                    "затем повторно проверяет их на выбранный день и продолжает мониторинг; новая внешняя сессия считается риском сразу. "
                    "Постоянный AI-ответчик отображается в live-мониторе отдельно."
                ),
                wraplength=790,
            ).pack(anchor="w", pady=(2, 10))

            contacts_main = section(tab_contacts, "Автоматическое добавление контактов")
            contact_match_geo_var = tk.BooleanVar(
                value=bool(self.config_data.get("contact_queue_match_geo", True))
            )
            contact_require_2fa_var = tk.BooleanVar(
                value=bool(self.config_data.get("contact_queue_require_2fa", True))
            )
            contact_start_days_var = tk.StringVar(
                value=str(self.config_data.get("contact_queue_start_days", 6))
            )
            contact_daily_min_var = tk.StringVar(
                value=str(self.config_data.get("contact_queue_daily_min", 1))
            )
            contact_daily_max_var = tk.StringVar(
                value=str(self.config_data.get("contact_queue_daily_max", 3))
            )
            contact_delay_min_var = tk.StringVar(
                value=str(round(float(self.config_data.get("contact_queue_delay_min_seconds", 1800) or 0) / 60, 2)).rstrip("0").rstrip(".")
            )
            contact_delay_max_var = tk.StringVar(
                value=str(round(float(self.config_data.get("contact_queue_delay_max_seconds", 5400) or 0) / 60, 2)).rstrip("0").rstrip(".")
            )
            contact_attempts_var = tk.StringVar(
                value=str(self.config_data.get("contact_queue_max_attempts", 2))
            )
            ttk.Label(
                contacts_main,
                text=(
                    "При включённой функции Автопилот автоматически использует все активные валидные аккаунты. "
                    "Отдельного ручного окна и ручного выбора аккаунтов больше нет."
                ),
                wraplength=750,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
            ttk.Checkbutton(
                contacts_main,
                text="Телефонные цели добавлять только аккаунтами того же GEO",
                variable=contact_match_geo_var,
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                contacts_main,
                text="Требовать завершённую 2FA перед добавлением контактов",
                variable=contact_require_2fa_var,
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(contacts_main, 3, "Начинать после полных суток", contact_start_days_var, "6")
            entry_row(contacts_main, 4, "Минимум добавлений на 24-часовой день аккаунта", contact_daily_min_var, "1")
            entry_row(contacts_main, 5, "Максимум добавлений на 24-часовой день аккаунта", contact_daily_max_var, "3")
            entry_row(contacts_main, 6, "Минимальная пауза между добавлениями, минут", contact_delay_min_var, "30")
            entry_row(contacts_main, 7, "Максимальная пауза между добавлениями, минут", contact_delay_max_var, "90")
            entry_row(contacts_main, 8, "Максимум попыток одной операции", contact_attempts_var, "2")
            ttk.Label(
                contacts_main,
                text=(
                    "Дневное значение фиксируется отдельно для каждого аккаунта до конца его текущих 24 часов. "
                    "Пауза также считается отдельно для каждого аккаунта."
                ),
                wraplength=750,
            ).grid(row=9, column=0, columnspan=3, sticky="w", pady=(7, 0))

            contact_targets_frame = section(tab_contacts, "Взаимные контакты между аккаунтами")
            ttk.Label(
                contact_targets_frame,
                text=(
                    "Источник контактов теперь формируется автоматически из активных валидных аккаунтов менеджера. "
                    "Для каждой подходящей пары выполняется взаимное добавление: аккаунт A добавляет B, после чего "
                    "аккаунт B в той же операции добавляет A. Внешний ручной список целей больше не используется."
                ),
                wraplength=750,
            ).pack(anchor="w", pady=(0, 8))
            ttk.Label(
                contact_targets_frame,
                text=(
                    "Одна взаимная пара расходует по одной контактной операции у каждого аккаунта. Перед запуском "
                    "проверяются возраст, 2FA, GEO, дневной лимит и собственный таймер обоих аккаунтов. Если второй "
                    "аккаунт ещё не готов, пара откладывается без расходования попытки."
                ),
                wraplength=750,
            ).pack(anchor="w", pady=(0, 6))
            ttk.Label(
                contact_targets_frame,
                text=(
                    "При включённом GEO-фильтре взаимные пары создаются только между аккаунтами одного GEO. "
                    "Добавление повторно безопасно: уже завершённая обратная половина пары повторно в дневной лимит не считается."
                ),
                wraplength=750,
            ).pack(anchor="w")

            advanced_runtime = section(tab_advanced, "Планировщик и параллельность")
            scheduler_tick_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_scheduler_tick_seconds", 5))
            )
            batch_size_var = tk.StringVar(value=str(self.config_data.get("ap_batch_size", 10)))
            session_cooldown_min_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_session_cooldown_min_seconds", 2))
            )
            session_cooldown_max_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_session_cooldown_max_seconds", 5))
            )
            resume_autopilot_var = tk.BooleanVar(
                value=bool(self.config_data.get("autopilot_resume_after_restart", True))
            )
            startup_delay_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_startup_delay_seconds", 20))
            )
            schedule_spread_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_schedule_spread_seconds", 60))
            )
            entry_row(advanced_runtime, 0, "Проверять расписание каждые, секунд", scheduler_tick_var, "5")
            entry_row(advanced_runtime, 1, "Размер рабочего пула: максимум одновременных операций", batch_size_var, "10")
            entry_row(advanced_runtime, 2, "Короткая пауза одной Session между задачами: минимум, сек", session_cooldown_min_var, "2")
            entry_row(advanced_runtime, 3, "Короткая пауза одной Session между задачами: максимум, сек", session_cooldown_max_var, "5")
            ttk.Checkbutton(
                advanced_runtime,
                text="Восстанавливать Автопилот после перезапуска программы, если он был включён",
                variable=resume_autopilot_var,
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(5, 2))
            entry_row(advanced_runtime, 5, "Задержка восстановления Автопилота после запуска, сек", startup_delay_var, "20")
            entry_row(
                advanced_runtime, 6,
                "Распределение новых стартов по рабочему окну: шаг, сек (0 = полностью случайно)",
                schedule_spread_var, "60"
            )
            priority_aging_var = tk.StringVar(value=str(self.config_data.get("autopilot_priority_aging_minutes", 15)))
            priority_boost_var = tk.StringVar(value=str(self.config_data.get("autopilot_priority_aging_max_boost", 15)))
            worker_shutdown_var = tk.StringVar(value=str(self.config_data.get("autopilot_worker_shutdown_timeout_seconds", 30)))
            entry_row(advanced_runtime, 7, "Защита очереди от долгого ожидания: шаг, минут (0 = выключена)", priority_aging_var, "15")
            entry_row(advanced_runtime, 8, "Максимальный бонус приоритета просроченной задачи", priority_boost_var, "15")
            entry_row(advanced_runtime, 9, "Ожидать завершение активных задач при остановке, сек", worker_shutdown_var, "30")
            ttk.Label(
                advanced_runtime,
                text=(
                    "Пул заполняется непрерывно: освободился слот — следующая готовая задача стартует сразу. "
                    "Старые просроченные задачи постепенно получают бонус приоритета, поэтому менее важные этапы не могут "
                    "ждать бесконечно при большой очереди. Синхронизация расписания выполняется пакетно: при сотнях аккаунтов "
                    "состояние больше не переписывается на диск сотни раз за один проход. При остановке текущим операциям "
                    "сначала даётся время завершиться, затем оставшиеся задачи отменяются и остаются повторяемыми."
                ),
                wraplength=750,
            ).grid(row=10, column=0, columnspan=3, sticky="w", pady=(6, 0))

            if initial_tab == "autopilot":
                notebook.select(notebook.tabs()[0])
            elif initial_tab == "contacts":
                notebook.select(notebook.tabs()[2])
            elif initial_tab == "advanced":
                notebook.select(notebook.tabs()[8])
            elif initial_tab == "sheets":
                notebook.select(notebook.tabs()[10])
            elif initial_tab == "updates":
                notebook.select(notebook.tabs()[11])
            elif initial_tab is None:
                try:
                    saved_index = int(self.config_data.get("ui_settings_tab", 0) or 0)
                except (TypeError, ValueError):
                    saved_index = 0
                tabs = notebook.tabs()
                if 0 <= saved_index < len(tabs):
                    notebook.select(tabs[saved_index])

            def remember_settings_tab(_event=None):
                try:
                    tabs = notebook.tabs()
                    selected = notebook.select()
                    if selected in tabs:
                        index = tabs.index(selected)
                        if self.config_data.get("ui_settings_tab") != index:
                            self.config_data["ui_settings_tab"] = index
                            self.persist_config()
                except Exception:
                    pass

            notebook.bind(
                "<<NotebookTabChanged>>",
                remember_settings_tab,
                add="+",
            )

            age_frame = section(tab_stages, "Возраст аккаунта")
            ttk.Label(
                age_frame,
                text=(
                    "Возраст считается по реальному времени от момента добавления аккаунта, независимо от работы программы. "
                    "Каждые полные 24 часа добавляют один прошедший день: если аккаунт добавлен в 23:50, следующий "
                    "24-часовой день начнётся только завтра в 23:50. Ниже задаётся, сколько полных суток должно пройти "
                    "до автоматического этапа."
                ),
                wraplength=750,
            ).grid(row=0, column=0, columnspan=3, sticky="w")

            profile_frame = section(tab_stages, "1. Автоматическое оформление")
            auto_profile_var = tk.BooleanVar(value=bool(self.config_data.get("safe_mode_auto_profile", True)))
            profile_days_var = tk.StringVar(value=str(self.config_data.get("ap_profile_days", 3)))
            profile_retry_var = tk.StringVar(value=str(self.config_data.get("profile_retry_minutes", 60)))
            username_attempts_var = tk.StringVar(value=str(self.config_data.get("profile_username_attempts", 5)))
            female_percent_var = tk.StringVar(value=str(self.config_data.get("profile_female_percent", 50)))
            phone_visibility_labels = {
                "Не менять": "no_change", "Все": "everyone",
                "Только контакты": "contacts", "Никто": "nobody",
            }
            phone_visibility_by_code = {value: key for key, value in phone_visibility_labels.items()}
            phone_visibility_var = tk.StringVar(value=phone_visibility_by_code.get(
                str(self.config_data.get("profile_phone_visibility", "no_change")), "Не менять"
            ))
            overwrite_name_var = tk.BooleanVar(value=bool(self.config_data.get("profile_overwrite_existing_name", False)))
            overwrite_bio_var = tk.BooleanVar(value=bool(self.config_data.get("profile_overwrite_existing_bio", False)))
            overwrite_avatar_var = tk.BooleanVar(value=bool(self.config_data.get("profile_overwrite_existing_avatar", False)))
            apply_privacy_var = tk.BooleanVar(value=bool(self.config_data.get("profile_apply_privacy", True)))
            ttk.Checkbutton(
                profile_frame,
                text="Автоматически установить имя, фамилию, аватар, BIO и свободный @username",
                variable=auto_profile_var
            ).pack(anchor="w", pady=3)
            ttk.Checkbutton(
                profile_frame, text="Перезаписывать уже существующее имя", variable=overwrite_name_var
            ).pack(anchor="w", pady=2)
            ttk.Checkbutton(
                profile_frame, text="Перезаписывать уже существующее BIO", variable=overwrite_bio_var
            ).pack(anchor="w", pady=2)
            ttk.Checkbutton(
                profile_frame, text="Перезаписывать уже существующую аватарку", variable=overwrite_avatar_var
            ).pack(anchor="w", pady=2)
            ttk.Checkbutton(
                profile_frame, text="Запретить звонки и приглашения в чаты при оформлении", variable=apply_privacy_var
            ).pack(anchor="w", pady=2)
            phone_visibility_row = ttk.Frame(profile_frame)
            phone_visibility_row.pack(fill="x", pady=3)
            ttk.Label(phone_visibility_row, text="Видимость номера при оформлении:").pack(side="left")
            ttk.Combobox(
                phone_visibility_row, textvariable=phone_visibility_var,
                values=list(phone_visibility_labels), state="readonly", width=20,
            ).pack(side="left", padx=8)
            profile_numbers = ttk.Frame(profile_frame)
            profile_numbers.pack(fill="x", pady=(6, 2))
            profile_numbers.columnconfigure(0, weight=1)
            entry_row(profile_numbers, 0, "Оформлять после полных суток", profile_days_var, "3")
            entry_row(profile_numbers, 1, "Повтор неполного оформления, минут", profile_retry_var, "60")
            entry_row(profile_numbers, 2, "Попыток подобрать свободный @username", username_attempts_var, "5")
            entry_row(profile_numbers, 3, "Женских профилей, %", female_percent_var, "50")
            ttk.Label(
                profile_numbers,
                text="Аватарка: одна случайная для каждого аккаунта по его стране и полу.",
                wraplength=750,
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(5, 0))
            ttk.Label(
                profile_numbers,
                text=(
                    "3 = оформление становится доступно ровно через 72 часа после добавления. "
                    "0 = доступно сразу. Реальное время продолжает идти, даже когда программа выключена."
                ),
                wraplength=750
            ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(5, 0))
            ttk.Label(
                profile_frame,
                text=(
                    "Имя, фамилия, BIO и username берутся только из профиль-пака страны и пола. "
                    "Ручного запуска оформления больше нет: его выполняет Автопилот."
                ),
                wraplength=750,
            ).pack(anchor="w", pady=(8, 0))
            ttk.Button(
                profile_frame, text="📁 Управление профиль-паками…",
                command=lambda: self.open_profile_manager(packs_only=True),
            ).pack(fill="x", pady=(8, 0))

            twofa_frame = section(tab_stages, "2. Двухфакторная защита")
            auto_2fa_var = tk.BooleanVar(value=bool(self.config_data.get("safe_mode_auto_2fa", True)))
            ap_2fa_days_var = tk.StringVar(value=str(self.config_data.get("ap_auto_2fa_days", 5)))
            ap_2fa_retry_var = tk.StringVar(value=str(self.config_data.get("ap_twofa_retry_minutes", 30)))
            ap_custom_2fa_var = tk.StringVar(value=str(self.config_data.get("ap_custom_2fa_pwd", "1")))
            ttk.Checkbutton(twofa_frame, text="Автоматически установить или заменить 2FA", variable=auto_2fa_var).grid(
                row=0, column=0, columnspan=3, sticky="w", pady=3
            )
            entry_row(twofa_frame, 1, "Выполнить после полных суток", ap_2fa_days_var, "5")
            entry_row(twofa_frame, 2, "Повторить незавершённую 2FA через, минут", ap_2fa_retry_var, "30")
            entry_row(twofa_frame, 3, "Новый пароль 2FA", ap_custom_2fa_var, "1", show="*")
            ttk.Label(
                twofa_frame,
                text=(
                    "5 = 2FA становится доступна ровно через 120 часов после добавления. "
                    "Если существующий пароль неизвестен, программа остановит этап и попросит его вручную."
                ),
                wraplength=750
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(5, 0))

            adaptation_frame = section(tab_stages, "3. Безопасная адаптация")
            safe_adaptation_var = tk.BooleanVar(value=bool(self.config_data.get("safe_adaptation_enabled", True)))
            adaptation_days_var = tk.StringVar(value=str(self.config_data.get("safe_adaptation_days", 3)))
            adaptation_checkpoints_var = tk.StringVar(
                value=str(self.config_data.get("safe_adaptation_checkpoints", 3))
            )
            adaptation_interval_var = tk.StringVar(
                value=str(self.config_data.get("safe_adaptation_interval_hours", 24))
            )
            ttk.Checkbutton(
                adaptation_frame, text="Включить безопасную адаптацию", variable=safe_adaptation_var
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(adaptation_frame, 1, "Минимальная продолжительность, дней", adaptation_days_var, "3")
            entry_row(adaptation_frame, 2, "Успешных контрольных проверок", adaptation_checkpoints_var, "3")
            entry_row(adaptation_frame, 3, "Интервал контрольных точек, часов", adaptation_interval_var, "24")
            ttk.Label(
                adaptation_frame,
                text=(
                    "Режим проверяет авторизацию, закреплённый прокси/GEO, SpamBot, 2FA и профиль, "
                    "ведёт прогресс и ставит аккаунт на паузу при проблеме. Он не создаёт искусственную "
                    "переписку, не подписывается на каналы и не обходит ограничения Telegram."
                ),
                wraplength=750,
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(5, 0))

            presence_frame = section(tab_stages, "4. Поддержание статуса «был недавно»")
            presence_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("presence_refresh_enabled", True))
            )
            presence_start_days_var = tk.StringVar(
                value=str(self.config_data.get("presence_refresh_start_days", 3))
            )
            presence_interval_days_var = tk.StringVar(
                value=str(self.config_data.get("presence_refresh_interval_days", 3))
            )
            presence_online_seconds_var = tk.StringVar(
                value=str(self.config_data.get("presence_online_seconds", 5))
            )
            last_seen_visibility_labels = {
                "Не менять": "no_change",
                "Все": "everyone",
                "Только контакты": "contacts",
                "Никто": "nobody",
            }
            last_seen_visibility_by_code = {
                value: key for key, value in last_seen_visibility_labels.items()
            }
            presence_last_seen_var = tk.StringVar(
                value=last_seen_visibility_by_code.get(
                    str(self.config_data.get("presence_last_seen_privacy", "nobody") or "nobody"),
                    "Никто",
                )
            )
            ttk.Checkbutton(
                presence_frame,
                text="Поддерживать недавнюю активность аккаунтов через Автопилот",
                variable=presence_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(
                presence_frame, 1, "Начинать после полных суток", presence_start_days_var, "3"
            )
            entry_row(
                presence_frame, 2, "Повторять каждые, суток", presence_interval_days_var, "3"
            )
            entry_row(
                presence_frame, 3, "Сколько держать статус онлайн, секунд", presence_online_seconds_var, "5"
            )
            ttk.Label(presence_frame, text="Последняя активность и «В сети»: ").grid(
                row=4, column=0, sticky="w", padx=(0, 10), pady=5
            )
            ttk.Combobox(
                presence_frame,
                textvariable=presence_last_seen_var,
                values=list(last_seen_visibility_labels),
                state="readonly",
                width=20,
            ).grid(row=4, column=1, sticky="ew", pady=5)
            ttk.Label(
                presence_frame,
                text="Рекомендуется: Никто",
            ).grid(row=4, column=2, sticky="w", padx=(12, 0), pady=5)
            ttk.Label(
                presence_frame,
                text=(
                    "После указанного возраста Автопилот раз в заданный интервал кратко отмечает аккаунт онлайн, "
                    "затем сразу переводит его офлайн. Точное время Last Seen можно скрыть настройкой «Никто», "
                    "тогда Telegram показывает приблизительные категории вроде «был недавно». Telegram сам определяет "
                    "границы этих категорий, поэтому надпись не может быть гарантирована поминутно."
                ),
                wraplength=750,
            ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))

            communication_frame = section(tab_stages, "5. 💬 Общение между аккаунтами")
            ai_managed_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("ai_managed_dialogs_enabled", False))
            )
            ai_managed_start_days_var = tk.StringVar(
                value=str(self.config_data.get("ai_managed_start_days", 7))
            )
            ai_managed_daily_min_var = tk.StringVar(value=str(self.config_data.get("ai_managed_daily_min", 30)))
            ai_managed_daily_max_var = tk.StringVar(value=str(self.config_data.get("ai_managed_daily_max", 40)))
            ai_managed_turns_min_var = tk.StringVar(value=str(self.config_data.get("ai_managed_dialog_turns_min", 4)))
            ai_managed_turns_max_var = tk.StringVar(value=str(self.config_data.get("ai_managed_dialog_turns_max", 8)))
            ai_managed_cooldown_min_var = tk.StringVar(
                value=str(self.config_data.get("ai_managed_pair_cooldown_min_minutes", 20))
            )
            ai_managed_cooldown_max_var = tk.StringVar(
                value=str(self.config_data.get("ai_managed_pair_cooldown_max_minutes", 60))
            )
            ai_managed_max_pairs_var = tk.StringVar(value=str(self.config_data.get("ai_managed_max_active_pairs", 5)))
            ttk.Checkbutton(
                communication_frame,
                text="Включить автоматические AI-диалоги между взаимными контактами менеджера",
                variable=ai_managed_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
            entry_row(communication_frame, 1, "Начинать общение после полных суток", ai_managed_start_days_var, "7")
            entry_row(communication_frame, 2, "Исходящих сообщений на аккаунт в сутки: минимум", ai_managed_daily_min_var, "30")
            entry_row(communication_frame, 3, "Исходящих сообщений на аккаунт в сутки: максимум", ai_managed_daily_max_var, "40")
            entry_row(communication_frame, 4, "Реплик в одном диалоге: минимум", ai_managed_turns_min_var, "4")
            entry_row(communication_frame, 5, "Реплик в одном диалоге: максимум", ai_managed_turns_max_var, "8")
            entry_row(communication_frame, 6, "Пауза между новыми диалогами пары, минут: минимум", ai_managed_cooldown_min_var, "20")
            entry_row(communication_frame, 7, "Пауза между новыми диалогами пары, минут: максимум", ai_managed_cooldown_max_var, "60")
            entry_row(communication_frame, 8, "Максимум одновременно активных пар", ai_managed_max_pairs_var, "5")
            ttk.Label(
                communication_frame,
                text=(
                    "Общение планируется Автопилотом заранее: пара и конкретное время сохраняются в расписании. "
                    "Аккаунт участвует только после указанного возраста, стадии ready, завершённой адаптации и взаимного "
                    "добавления в контакты. 30–40 — общий суточный бюджет исходящих сообщений аккаунта во всех диалогах. "
                    "Первый разговор пары за день начинается с приветствия; повторное приветствие в тот же день не добавляется. "
                    "При включённом этапе общения программа автоматически включает AI-ответчик вместе с Автопилотом."
                ),
                wraplength=750,
            ).grid(row=9, column=0, columnspan=3, sticky="w", pady=(8, 0))

            groups_frame = section(tab_stages, "6. 👥 Вступление в группы")
            group_join_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("group_join_enabled", False)))
            group_join_start_days_var = tk.StringVar(value=str(self.config_data.get("group_join_start_days", 7)))
            group_join_daily_min_var = tk.StringVar(value=str(self.config_data.get("group_join_daily_min", 1)))
            group_join_daily_max_var = tk.StringVar(value=str(self.config_data.get("group_join_daily_max", 3)))
            group_join_attempts_var = tk.StringVar(value=str(self.config_data.get("group_join_max_attempts_per_day", 5)))
            group_join_max_per_group_var = tk.StringVar(value=str(self.config_data.get("group_join_max_accounts_per_group", 3)))
            group_join_delay_min_var = tk.StringVar(value=str(self.config_data.get("group_join_delay_min_seconds", 2700)))
            group_join_delay_max_var = tk.StringVar(value=str(self.config_data.get("group_join_delay_max_seconds", 7200)))
            group_join_global_delay_var = tk.StringVar(value=str(self.config_data.get("group_join_global_delay_seconds", 0)))
            group_join_already_pause_var = tk.StringVar(value=str(self.config_data.get("group_join_already_pause_seconds", 0)))
            group_join_request_pause_var = tk.StringVar(value=str(self.config_data.get("group_join_request_pause_seconds", 0)))
            group_join_error_pause_var = tk.StringVar(value=str(self.config_data.get("group_join_error_pause_seconds", 60)))
            group_join_approval_retry_var = tk.StringVar(value=str(self.config_data.get("group_join_approval_retry_seconds", 21600)))
            group_join_error_retry_var = tk.StringVar(value=str(self.config_data.get("group_join_error_retry_seconds", 1800)))
            group_join_flood_extra_var = tk.StringVar(value=str(self.config_data.get("group_join_floodwait_extra_seconds", 0)))
            group_join_parallel_var = tk.StringVar(value=str(self.config_data.get("group_join_max_parallel", 3)))
            group_join_discover_var = tk.BooleanVar(
                value=bool(self.config_data.get("group_join_discover_enabled", False))
            )
            group_join_discover_queries_var = tk.StringVar(
                value=", ".join(
                    str(q) for q in (self.config_data.get("group_join_discover_queries") or []) if str(q).strip()
                )
            )
            group_join_discover_min_var = tk.StringVar(
                value=str(self.config_data.get("group_join_discover_min_members", 100))
            )
            group_join_discover_max_var = tk.StringVar(
                value=str(self.config_data.get("group_join_discover_max_members", 0))
            )
            group_join_discover_cooldown_var = tk.StringVar(
                value=str(self.config_data.get("group_join_discover_cooldown_minutes", 360))
            )
            ttk.Checkbutton(
                groups_frame,
                text="Включить автоматическое вступление в группы через Автопилот",
                variable=group_join_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
            entry_row(groups_frame, 1, "Начинать после полных суток", group_join_start_days_var, "7")
            entry_row(groups_frame, 2, "Новых вступлений на аккаунт в сутки: минимум", group_join_daily_min_var, "1")
            entry_row(groups_frame, 3, "Новых вступлений на аккаунт в сутки: максимум", group_join_daily_max_var, "3")
            entry_row(groups_frame, 4, "Максимум попыток на аккаунт в сутки (0 = без лимита)", group_join_attempts_var, "5")
            entry_row(
                groups_frame,
                5,
                "Максимум наших активных аккаунтов в одной группе (0 = без ограничения)",
                group_join_max_per_group_var,
                "3",
            )
            entry_row(groups_frame, 6, "Пауза между успешными вступлениями этой Session: минимум, сек", group_join_delay_min_var, "2700")
            entry_row(groups_frame, 7, "Пауза между успешными вступлениями этой Session: максимум, сек", group_join_delay_max_var, "7200")
            entry_row(groups_frame, 8, "Пауза между Telegram join-запросами разных аккаунтов, сек (0 = выключена)", group_join_global_delay_var, "0")
            entry_row(groups_frame, 9, "Пауза после «уже состоит», сек", group_join_already_pause_var, "0")
            entry_row(groups_frame, 10, "Пауза после отправки заявки на вступление, сек", group_join_request_pause_var, "0")
            entry_row(groups_frame, 11, "Пауза после обычной ошибки, сек", group_join_error_pause_var, "60")
            entry_row(groups_frame, 12, "Повтор проверки/заявки на вступление через, сек", group_join_approval_retry_var, "21600")
            entry_row(groups_frame, 13, "Повтор обычной ошибки через, сек", group_join_error_retry_var, "1800")
            entry_row(groups_frame, 14, "Дополнительная пауза поверх FloodWait Telegram, сек", group_join_flood_extra_var, "0")
            entry_row(groups_frame, 15, "Максимум одновременных join-задач (0 = общий лимит Автопилота)", group_join_parallel_var, "3")
            ttk.Label(groups_frame, text="Список групп — по одной ссылке или @username в строке:").grid(
                row=16, column=0, columnspan=3, sticky="w", pady=(10, 4)
            )
            group_links_text = tk.Text(groups_frame, height=8, wrap="none")
            group_links_text.grid(row=17, column=0, columnspan=3, sticky="nsew", pady=(0, 5))
            group_links_text.insert("1.0", "\n".join(self.group_join_queue.target_inputs()))
            groups_frame.rowconfigure(17, weight=1)
            stats = self.group_join_queue.summary()
            ttk.Label(
                groups_frame,
                text=(
                    f"Сейчас: активный пул {stats.get('active_pool', 0)} · ссылок {stats['targets']} · "
                    f"найдено автоматически {stats.get('auto_targets', 0)} · "
                    f"вступили {stats['joined']} · уже состояли {stats['already']} · "
                    f"заявок {stats['waiting']} · повторов {stats['retry']} · ошибок {stats['failed']}. "
                    "Лимит на одну группу считается только по текущему активному пулу: если активный аккаунт удалить/вывести из пула, его место освобождается. "
                    "Значение 0 означает без ограничения — тогда в группу могут вступить все активные аккаунты. "
                    "Поддерживаются @username, t.me/name, t.me/+invite и t.me/joinchat/invite. "
                    "Проверка права писать/CAPTCHA не влияет на успех: задача этапа — само членство. "
                    "0 в паузах означает отсутствие дополнительной паузы. FloodWait Telegram всегда соблюдается."
                ),
                wraplength=750,
            ).grid(row=18, column=0, columnspan=3, sticky="w", pady=(5, 0))
            ttk.Separator(groups_frame, orient="horizontal").grid(
                row=19, column=0, columnspan=3, sticky="ew", pady=(12, 8)
            )
            ttk.Checkbutton(
                groups_frame,
                text=(
                    "Искать группы самостоятельно: аккаунт сам находит публичные группы Telegram "
                    "по темам и вступает по тем же лимитам и паузам"
                ),
                variable=group_join_discover_var,
            ).grid(row=20, column=0, columnspan=3, sticky="w", pady=(0, 6))
            entry_row(groups_frame, 21, "Темы для поиска через запятую", group_join_discover_queries_var, "чат, общение", width=48)
            entry_row(groups_frame, 22, "Минимум участников в найденной группе", group_join_discover_min_var, "100")
            entry_row(groups_frame, 23, "Максимум участников (0 = без лимита)", group_join_discover_max_var, "0")
            entry_row(groups_frame, 24, "Пауза между поисками для одного аккаунта, минут", group_join_discover_cooldown_var, "360")
            ttk.Label(
                groups_frame,
                text=(
                    "Поиск выполняется тем же аккаунтом через Telegram-поиск и занимает один слот Автопилота. "
                    "Найденная публичная группа попадает в общий пул целей; если у аккаунта уже есть назначенная "
                    "группа из ручного списка, поиск ждёт. Найденные группы не стираются при сохранении ручного списка "
                    "и со временем удаляются автоматически, если аккаунт в них не вступал. Лимиты на группу, "
                    "квоты и паузы вступления действуют без изменений. Поиск заметен для Telegram, поэтому "
                    "по умолчанию выключен, кулдаун не может быть меньше 60 минут."
                ),
                wraplength=750,
            ).grid(row=25, column=0, columnspan=3, sticky="w", pady=(6, 0))

            read_frame = section(tab_stages, "7. 👀 Пассивное чтение групп")
            group_read_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("group_read_enabled", False)))
            group_read_mark_read_var = tk.BooleanVar(value=bool(self.config_data.get("group_read_mark_read", True)))
            group_read_prioritize_unread_var = tk.BooleanVar(
                value=bool(self.config_data.get("group_read_prioritize_unread", True))
            )
            group_read_skip_without_new_var = tk.BooleanVar(
                value=bool(self.config_data.get("group_read_skip_without_new", True))
            )
            group_read_daily_min_var = tk.StringVar(value=str(self.config_data.get("group_read_daily_min", 1)))
            group_read_daily_max_var = tk.StringVar(value=str(self.config_data.get("group_read_daily_max", 3)))
            group_read_messages_min_var = tk.StringVar(value=str(self.config_data.get("group_read_messages_min", 5)))
            group_read_messages_max_var = tk.StringVar(value=str(self.config_data.get("group_read_messages_max", 15)))
            group_read_dynamic_view_var = tk.BooleanVar(
                value=bool(self.config_data.get("group_read_dynamic_view_enabled", True))
            )
            group_read_view_min_var = tk.StringVar(value=str(self.config_data.get("group_read_view_min_seconds", 5)))
            group_read_view_max_var = tk.StringVar(value=str(self.config_data.get("group_read_view_max_seconds", 30)))
            group_read_view_base_var = tk.StringVar(value=str(self.config_data.get("group_read_view_base_seconds", 2)))
            group_read_chars_per_second_var = tk.StringVar(
                value=str(self.config_data.get("group_read_chars_per_second", 18))
            )
            group_read_media_seconds_var = tk.StringVar(
                value=str(self.config_data.get("group_read_media_extra_seconds", 3))
            )
            group_read_first_delay_var = tk.StringVar(value=str(self.config_data.get("group_read_first_delay_seconds", 300)))
            group_read_delay_min_var = tk.StringVar(value=str(self.config_data.get("group_read_delay_min_seconds", 1800)))
            group_read_delay_max_var = tk.StringVar(value=str(self.config_data.get("group_read_delay_max_seconds", 5400)))
            group_read_global_delay_var = tk.StringVar(value=str(self.config_data.get("group_read_global_delay_seconds", 0)))
            group_read_error_retry_var = tk.StringVar(value=str(self.config_data.get("group_read_error_retry_seconds", 1800)))
            group_read_no_new_retry_var = tk.StringVar(value=str(self.config_data.get("group_read_no_new_retry_seconds", 600)))
            group_read_flood_extra_var = tk.StringVar(value=str(self.config_data.get("group_read_floodwait_extra_seconds", 0)))
            group_read_parallel_var = tk.StringVar(value=str(self.config_data.get("group_read_max_parallel", 3)))
            ttk.Checkbutton(
                read_frame,
                text="Включить пассивное чтение групп через Автопилот",
                variable=group_read_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
            ttk.Checkbutton(
                read_frame,
                text="После получения истории отмечать группу прочитанной до последнего полученного сообщения",
                variable=group_read_mark_read_var,
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 4))
            ttk.Checkbutton(
                read_frame,
                text="В первую очередь выбирать группы, где есть непрочитанные сообщения",
                variable=group_read_prioritize_unread_var,
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(0, 4))
            ttk.Checkbutton(
                read_frame,
                text="Не считать посещением, если после прошлого просмотра новых сообщений нет",
                variable=group_read_skip_without_new_var,
            ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(0, 8))
            entry_row(read_frame, 4, "Посещений групп на аккаунт в сутки: минимум", group_read_daily_min_var, "1")
            entry_row(read_frame, 5, "Посещений групп на аккаунт в сутки: максимум", group_read_daily_max_var, "3")
            entry_row(read_frame, 6, "Последних сообщений получать за посещение: минимум", group_read_messages_min_var, "5")
            entry_row(read_frame, 7, "Последних сообщений получать за посещение: максимум", group_read_messages_max_var, "15")
            ttk.Checkbutton(
                read_frame,
                text="Динамически рассчитывать время просмотра по объёму новых сообщений",
                variable=group_read_dynamic_view_var,
            ).grid(row=8, column=0, columnspan=3, sticky="w", pady=(0, 6))
            entry_row(read_frame, 9, "Минимальное время просмотра, сек", group_read_view_min_var, "5")
            entry_row(read_frame, 10, "Максимальное время просмотра, сек", group_read_view_max_var, "30")
            entry_row(read_frame, 11, "Базовое время просмотра, сек", group_read_view_base_var, "2")
            entry_row(read_frame, 12, "Скорость чтения текста, символов/сек", group_read_chars_per_second_var, "18")
            entry_row(read_frame, 13, "Доп. время на сообщение с медиа, сек", group_read_media_seconds_var, "3")
            entry_row(read_frame, 14, "Первое чтение после вступления не раньше чем через, сек", group_read_first_delay_var, "300")
            entry_row(read_frame, 15, "Пауза между чтениями этой Session: минимум, сек", group_read_delay_min_var, "1800")
            entry_row(read_frame, 16, "Пауза между чтениями этой Session: максимум, сек", group_read_delay_max_var, "5400")
            entry_row(read_frame, 17, "Пауза между чтением разных аккаунтов, сек (0 = выключена)", group_read_global_delay_var, "0")
            entry_row(read_frame, 18, "Повтор после ошибки, сек", group_read_error_retry_var, "1800")
            entry_row(read_frame, 19, "Если новых сообщений нет — повторно проверить эту группу через, сек", group_read_no_new_retry_var, "600")
            entry_row(read_frame, 20, "Дополнительная пауза поверх FloodWait Telegram, сек", group_read_flood_extra_var, "0")
            entry_row(read_frame, 21, "Максимум одновременных read-задач (0 = общий лимит Автопилота)", group_read_parallel_var, "3")
            read_stats = self.group_join_queue.read_summary()
            ttk.Label(
                read_frame,
                text=(
                    f"Читаются только группы, где эта Session уже подтверждённо состоит через этап 6. "
                    f"Известных членств: {read_stats['memberships']} · уже читались пары: {read_stats['read_pairs']} · "
                    f"отметок прочтения: {read_stats.get('read_ack_pairs', 0)} · "
                    f"пропусков без новых сообщений: {read_stats.get('read_no_new_skips', 0)} · ошибок чтения: {read_stats['read_errors']}. "
                    "Перед полноценным просмотром программа быстро получает состояние доступных групп. Непрочитанные "
                    "имеют приоритет. Если группу уже читали и её текущее top_message не новее сохранённого "
                    "read_last_message_id, полноценное чтение, пауза просмотра и read-ack не выполняются, а дневной "
                    "лимит посещений не расходуется. Такая группа временно откладывается на отдельный таймер проверки. "
                    "Для самой Session Telegram-операции уже сериализуются единым session lock: пока идёт просмотр "
                    "группы, другая Telegram-операция этой же Session не выполняется одновременно. "
                    "При динамическом времени учитываются только реально полученные новые сообщения: базовая пауза + "
                    "объём нового текста / скорость чтения + добавка за сообщения с медиа. Итог всегда ограничивается "
                    "настроенными минимумом и максимумом. Если динамический режим выключен, используется прежний "
                    "случайный интервал между минимумом и максимумом."
                ),
                wraplength=750,
            ).grid(row=22, column=0, columnspan=3, sticky="w", pady=(7, 0))

            proxy_policy = section(tab_proxy_policy, "Автоназначение и защита")
            proxy_auto_assign_var = tk.BooleanVar(
                value=bool(self.config_data.get("proxy_auto_assign_by_geo", True))
            )
            proxy_require_new_var = tk.BooleanVar(
                value=bool(self.config_data.get("proxy_require_for_new_accounts", False))
            )
            proxy_sticky_default_var = tk.StringVar(
                value=str(self.config_data.get("proxy_default_sticky_minutes", 30))
            )
            proxy_parallel_default_var = tk.StringVar(
                value=str(self.config_data.get("proxy_default_max_parallel", 1))
            )
            proxy_accounts_default_var = tk.StringVar(
                value=str(self.config_data.get("proxy_default_max_accounts", 1))
            )
            proxy_timeout_var = tk.StringVar(
                value=str(self.config_data.get("proxy_test_timeout_seconds", 12))
            )
            proxy_identity_timeout_var = tk.StringVar(
                value=str(self.config_data.get("proxy_identity_timeout_seconds", 12))
            )
            proxy_strict_geo_var = tk.BooleanVar(
                value=bool(self.config_data.get("proxy_require_verified_geo_for_assignment", True))
            )
            proxy_disable_mismatch_var = tk.BooleanVar(
                value=bool(self.config_data.get("proxy_disable_on_geo_mismatch", True))
            )
            proxy_unique_ip_var = tk.BooleanVar(
                value=bool(self.config_data.get("proxy_unique_ip_required", True))
            )
            proxy_identity_ttl_var = tk.StringVar(
                value=str(self.config_data.get("proxy_route_identity_ttl_minutes", 30))
            )
            proxy_unique_attempts_var = tk.StringVar(
                value=str(self.config_data.get("proxy_unique_ip_attempts", 5))
            )
            ttk.Checkbutton(
                proxy_policy,
                text="Автоматически назначать наименее загруженный прокси того же ГЕО",
                variable=proxy_auto_assign_var
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                proxy_policy,
                text="Для новых аккаунтов запрещать прямое подключение, если подходящего прокси нет",
                variable=proxy_require_new_var
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                proxy_policy,
                text="Назначать только прокси с подтверждённым фактическим GEO",
                variable=proxy_strict_geo_var,
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                proxy_policy,
                text="Автоматически выключать прокси при несовпадении GEO",
                variable=proxy_disable_mismatch_var,
            ).grid(row=3, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                proxy_policy,
                text="Требовать отдельный выходной IP для каждого аккаунта",
                variable=proxy_unique_ip_var,
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(
                proxy_policy, 5,
                "Повторно проверять IP аккаунта через, минут (0 = каждое подключение)",
                proxy_identity_ttl_var, "30"
            )
            entry_row(proxy_policy, 6, "Попыток получить уникальный Sticky-IP", proxy_unique_attempts_var, "5")
            entry_row(proxy_policy, 7, "Таймаут проверки proxy → Telegram, секунд", proxy_timeout_var, "12")
            ttk.Label(
                proxy_policy,
                text=(
                    "Обычные прокси работают строго 1:1. Для мобильного шлюза выберите режим Sticky "
                    "в карточке прокси: программа закрепит за каждым аккаунтом собственную Session, "
                    "проверит IP и не допустит смену страны. Интервал 0 проверяет маршрут перед каждым "
                    "новым подключением (надёжнее, но создаёт больше проверочных запросов)."
                ),
                wraplength=750
            ).grid(row=8, column=0, columnspan=3, sticky="w", pady=(5, 0))

            proxy_defaults = section(tab_proxy_policy, "Значения для новых прокси")
            entry_row(
                proxy_defaults, 0, "Sticky-период до следующей ротации, минут",
                proxy_sticky_default_var, "30"
            )
            entry_row(
                proxy_defaults, 1, "Лимит назначаемых аккаунтов",
                proxy_accounts_default_var, "1"
            )
            entry_row(
                proxy_defaults, 2, "Одновременно подключённых Session",
                proxy_parallel_default_var, "1"
            )
            entry_row(
                proxy_defaults, 3, "Таймаут проверки фактического IP/GEO, секунд",
                proxy_identity_timeout_var, "12"
            )
            ttk.Label(
                proxy_defaults,
                text=(
                    "Эти значения подставляются только при создании нового прокси. "
                    "Для уже добавленного прокси используйте кнопку «Изменить»: его режим, лимиты "
                    "и Sticky-период не будут перезаписаны общей настройкой."
                ),
                wraplength=750,
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(6, 0))

            discovery_policy = section(tab_proxy_policy, "Первичная проверка Session без номера")
            no_discovery_proxy = "— Не выбран: использовать обычную политику —"
            discovery_proxy_by_label = {}
            discovery_label_by_id = {}
            for proxy in self.config_data.get("proxies", []):
                usable = (
                    bool(proxy.get("enabled", True))
                    and bool(proxy.get("geo_verified", False))
                    and not bool(proxy.get("geo_mismatch", False))
                    and proxy.get("assignment_eligible", True) is not False
                    and parse_proxy_universal(
                        render_proxy_route(
                            proxy,
                            "settingscheck" if proxy_route_mode(proxy) == "sticky_gateway" else ""
                        )
                    ) is not None
                )
                marker = "✅" if usable else "⚠️"
                title = proxy.get("name") or f"{proxy.get('host')}:{proxy.get('port')}"
                label = (
                    f"{marker} {title} · {proxy.get('country', 'ГЕО не указано')} · "
                    f"{proxy.get('host')}:{proxy.get('port')} [{proxy.get('id')}]"
                )
                discovery_proxy_by_label[label] = str(proxy.get("id", ""))
                discovery_label_by_id[str(proxy.get("id", ""))] = label
            saved_discovery_id = str(self.config_data.get("proxy_discovery_proxy_id", "") or "")
            discovery_proxy_var = tk.StringVar(
                value=discovery_label_by_id.get(saved_discovery_id, no_discovery_proxy)
            )
            ttk.Label(
                discovery_policy,
                text="Прокси для первого подключения импортированной Session:",
                wraplength=720,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 5))
            ttk.Combobox(
                discovery_policy,
                textvariable=discovery_proxy_var,
                state="readonly",
                values=[no_discovery_proxy] + list(discovery_proxy_by_label.keys()),
                width=78,
            ).grid(row=1, column=0, columnspan=3, sticky="ew", pady=5)
            ttk.Label(
                discovery_policy,
                text=(
                    "Через него программа только узнаёт настоящий номер неизвестной Session. "
                    "После успешной проверки этот прокси снимается, и аккаунту назначается "
                    "проверенный прокси его страны. ✅ — подходит; ⚠️ — сначала нужно проверить или включить."
                ),
                wraplength=750,
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(5, 0))

            client_type_labels = {
                "Telegram Android (рекомендуется)": "telegram_android",
                "Telegram X": "telegram_android_x",
            }
            client_type_label_by_value = {
                value: label for label, value in client_type_labels.items()
            }
            client_profile_frame = section(tab_health, "Профиль новых Session")
            client_type_var = tk.StringVar(value=client_type_label_by_value.get(
                self.config_data.get("default_client_type", "telegram_android"),
                "Telegram Android (рекомендуется)",
            ))
            ttk.Label(
                client_profile_frame, text="Какой клиент закреплять за новой Session:"
            ).grid(row=0, column=0, sticky="w", pady=4)
            ttk.Combobox(
                client_profile_frame, textvariable=client_type_var, state="readonly",
                values=list(client_type_labels.keys()), width=34,
            ).grid(row=0, column=1, sticky="ew", pady=4)
            ttk.Label(
                client_profile_frame,
                text=(
                    "API, модель, SDK, версия Telegram и языки выбираются одним согласованным набором, "
                    "закрепляются за аккаунтом и не меняются при следующих запусках. Настройка влияет "
                    "только на новые Session; профиль уже подключённых аккаунтов не подменяется."
                ),
                wraplength=750,
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(5, 0))

            health_main = section(tab_health, "Диагностика и проверки")
            diagnostics_var = tk.BooleanVar(value=bool(self.config_data.get("safe_mode_diagnostics_on_start", True)))
            autorun_health_var = tk.BooleanVar(value=bool(self.config_data.get("safe_mode_health_on_start", True)))
            health_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("health_check_enabled", True)))
            health_on_start_var = tk.BooleanVar(value=bool(self.config_data.get("health_check_on_start", True)))
            health_start_delay_var = tk.StringVar(value=str(self.config_data.get("health_check_start_delay_seconds", 60)))
            health_interval_var = tk.StringVar(value=str(self.config_data.get("health_check_interval_hours", 12)))
            spam_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("spam_check_enabled", True)))
            spam_fail_closed_var = tk.BooleanVar(
                value=bool(self.config_data.get("spam_fail_closed_unknown", True))
            )
            spam_interval_var = tk.StringVar(value=str(self.config_data.get("spam_check_interval_hours", 24)))
            spam_timeout_var = tk.StringVar(value=str(self.config_data.get("spam_check_timeout_seconds", 25)))

            ttk.Checkbutton(
                health_main, text="Диагностика при запуске Автопилота", variable=diagnostics_var
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                health_main, text="Сразу проверить все Session при запуске Автопилота", variable=autorun_health_var
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                health_main, text="Включить фоновые проверки, когда Автопилот выключен", variable=health_enabled_var
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 3))
            ttk.Checkbutton(
                health_main,
                text="Первую фоновую проверку выполнять после запуска программы",
                variable=health_on_start_var,
            ).grid(row=3, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(health_main, 4, "Задержка первой фоновой проверки, секунд", health_start_delay_var, "60")
            entry_row(health_main, 5, "Интервал фоновых проверок, часов", health_interval_var, "12")
            ttk.Checkbutton(
                health_main, text="Проверять ограничения через официальный @SpamBot",
                variable=spam_enabled_var,
            ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(8, 3))
            entry_row(health_main, 7, "Интервал SpamBot, часов", spam_interval_var, "24")
            entry_row(health_main, 8, "Таймаут ответа SpamBot, секунд", spam_timeout_var, "25")
            ttk.Checkbutton(
                health_main,
                text="При неизвестном/ошибочном ответе SpamBot блокировать исходящие действия",
                variable=spam_fail_closed_var,
            ).grid(row=9, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Label(
                health_main,
                text=(
                    "Два запуска проверки больше не выглядят как дубли: верхний относится к нажатию «Автопилот», "
                    "а фоновая проверка ниже работает только когда Автопилот выключен. Можно указывать дробные "
                    "часы, например 0.5 = 30 минут."
                ),
                wraplength=750,
            ).grid(row=10, column=0, columnspan=3, sticky="w", pady=(5, 0))

            backup_frame = section(tab_reliability, "Резервные копии")
            backup_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("backup_enabled", True)))
            backup_interval_var = tk.StringVar(value=str(self.config_data.get("backup_interval_hours", 24)))
            backup_retention_var = tk.StringVar(value=str(self.config_data.get("backup_retention_count", 10)))
            backup_retention_days_var = tk.StringVar(value=str(self.config_data.get("backup_retention_days", 7)))
            quarantine_retention_days_var = tk.StringVar(
                value=str(self.config_data.get("quarantine_retention_days", 7))
            )
            ttk.Checkbutton(
                backup_frame, text="Автоматически сохранять SQLite, настройки и Session",
                variable=backup_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(backup_frame, 1, "Интервал копирования, часов", backup_interval_var, "24")
            entry_row(backup_frame, 2, "Количество хранимых копий", backup_retention_var, "10")
            entry_row(backup_frame, 3, "Backup: хранить не дольше, дней", backup_retention_days_var, "7")
            entry_row(backup_frame, 4, "Корзина: хранить не дольше, дней", quarantine_retention_days_var, "7")
            ttk.Label(
                backup_frame,
                text=(
                    "0 отключает очистку по возрасту. Последняя корректная резервная копия всегда сохраняется. "
                    "Ручную копию можно защитить AES-256 отдельным паролем. Для зашифрованных "
                    "автоматических копий задайте переменную среды TAM_BACKUP_PASSWORD до запуска."
                ),
                wraplength=750,
            ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))

            runtime_frame = section(tab_reliability, "24/7 стабильность")
            runtime_housekeeping_var = tk.BooleanVar(value=bool(self.config_data.get("runtime_housekeeping_enabled", True)))
            runtime_housekeeping_interval_var = tk.StringVar(value=str(self.config_data.get("runtime_housekeeping_interval_minutes", 60)))
            runtime_ram_warning_var = tk.StringVar(value=str(self.config_data.get("runtime_ram_warning_mb", 1536)))
            runtime_log_max_var = tk.StringVar(value=str(self.config_data.get("runtime_log_max_mb", 10)))
            runtime_log_backups_var = tk.StringVar(value=str(self.config_data.get("runtime_log_backup_count", 5)))
            runtime_ai_ttl_var = tk.StringVar(value=str(self.config_data.get("runtime_ai_cache_ttl_hours", 24)))
            runtime_ai_max_var = tk.StringVar(value=str(self.config_data.get("runtime_ai_cache_max_dialogs", 500)))
            runtime_event_days_var = tk.StringVar(value=str(self.config_data.get("runtime_event_retention_days", 90)))
            runtime_job_days_var = tk.StringVar(value=str(self.config_data.get("runtime_job_retention_days", 30)))
            runtime_ui_perf_var = tk.StringVar(value=str(self.config_data.get("ui_perf_log_threshold_ms", 100)))
            ttk.Checkbutton(runtime_frame, text="Включить фоновое обслуживание для непрерывной работы", variable=runtime_housekeeping_var).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(runtime_frame, 1, "Интервал housekeeping, минут", runtime_housekeeping_interval_var, "60")
            entry_row(runtime_frame, 2, "Предупреждать при RAM выше, MB (0 = выкл.)", runtime_ram_warning_var, "1536")
            entry_row(runtime_frame, 3, "Максимальный размер app/startup log, MB", runtime_log_max_var, "10")
            entry_row(runtime_frame, 4, "Количество архивных log-файлов", runtime_log_backups_var, "5")
            entry_row(runtime_frame, 5, "RAM-кеш AI-диалогов: TTL, часов (0 = без TTL)", runtime_ai_ttl_var, "24")
            entry_row(runtime_frame, 6, "RAM-кеш AI-диалогов: максимум диалогов (0 = без лимита)", runtime_ai_max_var, "500")
            entry_row(runtime_frame, 7, "SQLite события: хранить дней (0 = без срока)", runtime_event_days_var, "90")
            entry_row(runtime_frame, 8, "Завершённые SQLite jobs: хранить дней (0 = без срока)", runtime_job_days_var, "30")
            entry_row(runtime_frame, 9, "Писать [UI PERF] если действие медленнее, ms (0 = всё)", runtime_ui_perf_var, "100")
            ttk.Label(
                runtime_frame,
                text=(
                    "Housekeeping очищает завершённые Future, ограничивает RAM-кеши, освобождает клиентов удалённых "
                    "аккаунтов, ротирует логи и запускает лёгкий PRAGMA optimize. Активная папка sessions/ защищена: "
                    "housekeeping и автоочистка хранилища не имеют права удалять из неё .session. Если live .session "
                    "исчезнет во время housekeeping, защита остановит следующие циклы и запишет предупреждение. "
                    "Отдельное подтверждённое удаление аккаунта через Корзину остаётся самостоятельной операцией."
                ),
                wraplength=750,
            ).grid(row=10, column=0, columnspan=3, sticky="w", pady=(6, 0))

            stop_frame = section(tab_reliability, "Аварийный автостоп")
            stop_banned_var = tk.StringVar(value=str(self.config_data.get("auto_stop_banned_threshold", 3)))
            stop_spam_var = tk.StringVar(value=str(self.config_data.get("auto_stop_spam_threshold", 2)))
            stop_flood_var = tk.StringVar(value=str(self.config_data.get("auto_stop_floodwait_threshold", 5)))
            stop_proxy_var = tk.StringVar(value=str(self.config_data.get("auto_stop_proxy_error_threshold", 5)))
            entry_row(stop_frame, 0, "Стоп при заблокированных аккаунтах", stop_banned_var, "3")
            entry_row(stop_frame, 1, "Стоп при ограничениях SpamBot", stop_spam_var, "2")
            entry_row(stop_frame, 2, "Стоп при FloodWait", stop_flood_var, "5")
            entry_row(stop_frame, 3, "Стоп при ошибках proxy/сети", stop_proxy_var, "5")
            ttk.Label(
                stop_frame,
                text="0 отключает конкретный порог. После автостопа требуется ручная проверка базы.",
                wraplength=750,
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(5, 0))

            ai_connection = section(tab_ai, "💸 AI: минимальная стоимость")
            ai_mode_labels = {
                "Авто — сначала бесплатно / локально": "auto",
                "Пользовательский API": "custom",
            }
            ai_mode_reverse = {value: key for key, value in ai_mode_labels.items()}
            ai_provider_mode_var = tk.StringVar(
                value=ai_mode_reverse.get(str(self.config_data.get("ai_provider_mode", "auto") or "auto"),
                                          "Авто — сначала бесплатно / локально")
            )
            ttk.Label(ai_connection, text="Режим AI").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
            ttk.Combobox(
                ai_connection, textvariable=ai_provider_mode_var, state="readonly",
                values=list(ai_mode_labels.keys()), width=38,
            ).grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)
            ttk.Label(
                ai_connection,
                text=(
                    "В режиме «Авто» порядок фиксирован: OpenRouter FREE → локальный Ollama → дешёвый платный fallback. "
                    "Платный источник используется только если он явно включён и месячный бюджет ещё не исчерпан."
                ),
                wraplength=760,
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 10))

            ai_free_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("ai_free_openrouter_enabled", True)))
            ai_openrouter_key_var = tk.StringVar(value=str(self.config_data.get("ai_openrouter_api_key", "") or ""))
            ai_openrouter_model_var = tk.StringVar(value=str(self.config_data.get("ai_openrouter_free_model", "openrouter/free") or "openrouter/free"))
            ttk.Checkbutton(
                ai_connection, text="1. OpenRouter FREE — $0 за токены", variable=ai_free_enabled_var
            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(2, 4))
            entry_row(ai_connection, 3, "OpenRouter API Key", ai_openrouter_key_var, "ключ OpenRouter", width=32, show="*")
            entry_row(ai_connection, 4, "Free-модель / router", ai_openrouter_model_var, "openrouter/free", width=32)

            ai_local_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("ai_local_enabled", False)))
            ai_local_url_var = tk.StringVar(value=str(self.config_data.get("ai_local_url", "http://127.0.0.1:11434/v1/chat/completions") or ""))
            ai_local_model_var = tk.StringVar(value=str(self.config_data.get("ai_local_model", "qwen3:4b") or "qwen3:4b"))
            ai_local_timeout_var = tk.StringVar(value=str(self.config_data.get("ai_local_timeout_seconds", 8)))
            ttk.Checkbutton(
                ai_connection, text="2. Локальный Ollama — $0 за токены", variable=ai_local_enabled_var
            ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 4))
            entry_row(ai_connection, 6, "Ollama URL", ai_local_url_var, "http://127.0.0.1:11434/v1/chat/completions", width=42)
            entry_row(ai_connection, 7, "Локальная модель", ai_local_model_var, "qwen3:4b", width=32)
            entry_row(ai_connection, 8, "Таймаут локальной модели, секунд", ai_local_timeout_var, "8")

            ai_paid_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("ai_paid_fallback_enabled", False)))
            ai_paid_key_var = tk.StringVar(value=str(self.config_data.get("ai_paid_api_key", "") or ""))
            ai_paid_url_var = tk.StringVar(value=str(self.config_data.get("ai_paid_api_url", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions") or ""))
            ai_paid_model_var = tk.StringVar(value=str(self.config_data.get("ai_paid_model", "gemini-2.5-flash-lite") or "gemini-2.5-flash-lite"))
            ai_paid_input_price_var = tk.StringVar(value=str(self.config_data.get("ai_paid_input_price_per_million", 0.10)))
            ai_paid_output_price_var = tk.StringVar(value=str(self.config_data.get("ai_paid_output_price_per_million", 0.40)))
            ai_monthly_budget_var = tk.StringVar(value=str(self.config_data.get("ai_monthly_budget_usd", 3.0)))
            ttk.Checkbutton(
                ai_connection, text="3. Дешёвый облачный fallback — только при необходимости", variable=ai_paid_enabled_var
            ).grid(row=9, column=0, columnspan=3, sticky="w", pady=(10, 4))
            entry_row(ai_connection, 10, "Fallback API Key", ai_paid_key_var, "например Gemini API key", width=32, show="*")
            entry_row(ai_connection, 11, "Fallback URL", ai_paid_url_var, "Gemini OpenAI-compatible endpoint", width=42)
            entry_row(ai_connection, 12, "Fallback модель", ai_paid_model_var, "gemini-2.5-flash-lite", width=32)
            entry_row(ai_connection, 13, "Цена input, $ / 1M токенов", ai_paid_input_price_var, "0.10")
            entry_row(ai_connection, 14, "Цена output, $ / 1M токенов", ai_paid_output_price_var, "0.40")
            entry_row(ai_connection, 15, "Жёсткий месячный бюджет программы, $", ai_monthly_budget_var, "3.00")

            ai_max_output_tokens_var = tk.StringVar(value=str(self.config_data.get("ai_max_output_tokens", 80)))
            ai_request_timeout_var = tk.StringVar(value=str(self.config_data.get("ai_request_timeout_seconds", 20)))
            entry_row(ai_connection, 16, "Максимум токенов одного ответа", ai_max_output_tokens_var, "80")
            entry_row(ai_connection, 17, "Таймаут облачного запроса, секунд", ai_request_timeout_var, "20")

            ttk.Separator(ai_connection, orient="horizontal").grid(row=18, column=0, columnspan=3, sticky="ew", pady=10)
            ttk.Label(
                ai_connection, text="Пользовательский API (используется только в режиме «Пользовательский API»)",
            ).grid(row=19, column=0, columnspan=3, sticky="w", pady=(0, 4))
            ai_key_var = tk.StringVar(value=self.config_data.get("ai_api_key", ""))
            ai_url_var = tk.StringVar(value=str(self.config_data.get("ai_api_url", "")))
            ai_model_var = tk.StringVar(value=str(self.config_data.get("ai_model") or "openai/gpt-oss-20b"))
            ai_custom_input_price_var = tk.StringVar(value=str(self.config_data.get("ai_custom_input_price_per_million", 0.0)))
            ai_custom_output_price_var = tk.StringVar(value=str(self.config_data.get("ai_custom_output_price_per_million", 0.0)))
            entry_row(ai_connection, 20, "Custom API Key", ai_key_var, "ключ вашего провайдера", width=32, show="*")
            entry_row(ai_connection, 21, "Custom URL API", ai_url_var, "OpenAI-compatible URL", width=42)
            entry_row(ai_connection, 22, "Custom модель", ai_model_var, "model id", width=32)
            entry_row(ai_connection, 23, "Custom input, $ / 1M (для статистики)", ai_custom_input_price_var, "0")
            entry_row(ai_connection, 24, "Custom output, $ / 1M (для статистики)", ai_custom_output_price_var, "0")

            usage = self.auth.ai_router.summary()
            usage_day = usage.get("day", {})
            usage_month = usage.get("month", {})
            ai_usage_var = tk.StringVar(value=(
                f"Сегодня: {int(usage_day.get('requests', 0) or 0)} запросов · "
                f"{int(usage_day.get('input_tokens', 0) or 0)} input + {int(usage_day.get('output_tokens', 0) or 0)} output · "
                f"~${float(usage_day.get('cost_usd', 0.0) or 0.0):.4f}\n"
                f"Этот месяц: {int(usage_month.get('requests', 0) or 0)} запросов · "
                f"~${float(usage_month.get('cost_usd', 0.0) or 0.0):.4f}"
            ))
            ttk.Label(ai_connection, textvariable=ai_usage_var, wraplength=760).grid(
                row=25, column=0, columnspan=3, sticky="w", pady=(10, 0)
            )
            ai_connection.columnconfigure(1, weight=1)

            ai_rules = section(tab_ai, "Собеседники и лимиты")
            ai_delay_min_var = tk.StringVar(value=str(self.config_data.get("ai_reply_delay_min", 3)))
            ai_delay_max_var = tk.StringVar(value=str(self.config_data.get("ai_reply_delay_max", 7)))
            ai_window_var = tk.StringVar(value=str(self.config_data.get("ai_reply_window_seconds", 600)))
            ai_replies_var = tk.StringVar(value=str(self.config_data.get("ai_max_replies_per_window", 3)))
            ai_history_var = tk.StringVar(value=str(self.config_data.get("ai_history_messages", 6)))
            ai_typing_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("ai_typing_enabled", True)))
            ai_typing_read_min_var = tk.StringVar(value=str(self.config_data.get("ai_typing_read_delay_min", 1)))
            ai_typing_read_max_var = tk.StringVar(value=str(self.config_data.get("ai_typing_read_delay_max", 3)))
            ai_typing_cps_var = tk.StringVar(value=str(self.config_data.get("ai_typing_chars_per_second", 7)))
            ai_typing_min_var = tk.StringVar(value=str(self.config_data.get("ai_typing_min_seconds", 2)))
            ai_typing_max_var = tk.StringVar(value=str(self.config_data.get("ai_typing_max_seconds", 10)))
            ttk.Label(
                ai_rules,
                text=(
                    "AI отвечает только пользователям, которые реально находятся в контактах Telegram конкретного аккаунта. "
                    "Отдельный белый список @username/ID/номеров больше не нужен. Неизвестные пользователи игнорируются."
                ),
                wraplength=750,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
            entry_row(ai_rules, 1, "Минимальная задержка ответа, секунд (если typing выключен)", ai_delay_min_var, "3")
            entry_row(ai_rules, 2, "Максимальная задержка ответа, секунд (если typing выключен)", ai_delay_max_var, "7")
            entry_row(ai_rules, 3, "Окно лимита ответов, секунд", ai_window_var, "600")
            entry_row(ai_rules, 4, "Ответов одному контакту за окно", ai_replies_var, "3")
            entry_row(ai_rules, 5, "Сообщений истории на диалог", ai_history_var, "6")
            ttk.Checkbutton(
                ai_rules,
                text="💬 Показывать собеседнику стандартное Telegram «печатает…» перед AI-ответом",
                variable=ai_typing_enabled_var,
            ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(8, 3))
            entry_row(ai_rules, 7, "Пауза чтения до «печатает…»: минимум, сек", ai_typing_read_min_var, "1")
            entry_row(ai_rules, 8, "Пауза чтения до «печатает…»: максимум, сек", ai_typing_read_max_var, "3")
            entry_row(ai_rules, 9, "Скорость набора, символов/сек", ai_typing_cps_var, "7")
            entry_row(ai_rules, 10, "Минимум «печатает…», секунд", ai_typing_min_var, "2")
            entry_row(ai_rules, 11, "Максимум «печатает…», секунд", ai_typing_max_var, "10")
            ttk.Label(
                ai_rules,
                text=(
                    "При включённом typing программа сначала делает небольшую паузу чтения, затем показывает настоящее "
                    "Telegram «печатает…» во время генерации и подготовки ответа. Длительность зависит от длины сообщения."
                ),
                wraplength=750,
            ).grid(row=12, column=0, columnspan=3, sticky="w", pady=(7, 0))

            ttk.Label(
                ai_rules,
                text=(
                    "Механика применяется и к обычному AI-ответчику, и к AI↔AI общению между аккаунтами Автопилота."
                ),
                wraplength=750,
            ).grid(row=13, column=0, columnspan=3, sticky="w", pady=(4, 0))

            ai_prompt_frame = section(tab_ai, "Инструкция для AI")
            ai_prompt_txt = self._create_themed_text(ai_prompt_frame, height=7, wrap="word")
            ai_prompt_txt.pack(fill="x")
            ai_prompt_txt.insert("1.0", self.config_data.get("ai_system_prompt", ""))
            test_generate_ai_var = tk.BooleanVar(value=bool(self.config_data.get("test_mode_generate_ai", False)))
            ttk.Checkbutton(
                ai_prompt_frame,
                text="В тестовом режиме отправлять входящий текст AI-провайдеру для предпросмотра",
                variable=test_generate_ai_var
            ).pack(anchor="w", pady=(8, 0))

            ui_frame = section(tab_ui, "Оформление программы")
            theme_var = tk.StringVar(value=self.current_theme_name)
            ui_open_maximized_var = tk.BooleanVar(value=bool(self.config_data.get("ui_open_maximized", True)))
            ui_minimize_to_tray_var = tk.BooleanVar(
                value=bool(self.config_data.get("ui_minimize_to_tray_on_close", True))
            )
            windows_autostart_var = tk.BooleanVar(
                value=bool(self.config_data.get("windows_autostart_enabled", False))
            )
            ui_font_size_var = tk.StringVar(value=str(self.config_data.get("ui_font_size", 11)))
            ui_scale_percent_var = tk.StringVar(value=str(self.config_data.get("ui_scale_percent", 100)))
            ttk.Label(ui_frame, text="Тема интерфейса:").pack(anchor="w")
            ttk.Combobox(ui_frame, textvariable=theme_var, state="readonly", values=list(THEMES.keys())).pack(fill="x", pady=5)
            ttk.Checkbutton(ui_frame, text="Запускать основное окно сразу развернутым", variable=ui_open_maximized_var).pack(anchor="w", pady=(8, 4))
            ttk.Checkbutton(
                ui_frame,
                text="При нажатии × не закрывать программу, а сворачивать её в системный трей",
                variable=ui_minimize_to_tray_var,
            ).pack(anchor="w", pady=(4, 4))
            ttk.Label(
                ui_frame,
                text=(
                    "В трее программа продолжает работать: Автопилот, расписание, таблицы и фоновые проверки не останавливаются. "
                    "Вернуть окно можно двойным кликом по значку или через меню «Открыть». Полный выход — через «Выйти из программы» в меню трея."
                ),
                wraplength=760,
            ).pack(anchor="w", pady=(0, 8))
            ttk.Checkbutton(
                ui_frame,
                text="Запускать Telegram Account Manager вместе с Windows",
                variable=windows_autostart_var,
            ).pack(anchor="w", pady=(2, 8))
            font_scale_wrap = ttk.Frame(ui_frame)
            font_scale_wrap.pack(fill="x", pady=4)
            ttk.Label(font_scale_wrap, text="Размер шрифта интерфейса").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
            ttk.Entry(font_scale_wrap, textvariable=ui_font_size_var, width=10).grid(row=0, column=1, sticky="w", pady=4)
            ttk.Label(font_scale_wrap, text="Оптимально: 11–12").grid(row=0, column=2, sticky="w", padx=(12, 0), pady=4)
            ttk.Label(font_scale_wrap, text="Масштаб интерфейса, %").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
            ttk.Entry(font_scale_wrap, textvariable=ui_scale_percent_var, width=10).grid(row=1, column=1, sticky="w", pady=4)
            ttk.Label(font_scale_wrap, text="Оптимально: 100–125").grid(row=1, column=2, sticky="w", padx=(12, 0), pady=4)
            ttk.Label(
                ui_frame,
                text=(
                    "Новая тема Neon Pulse сделана под иконку приложения: глубокий тёмно-синий фон, голубой акцент и более чистые элементы. "
                    "Эмодзи в основных кнопках и вкладках убраны, чтобы интерфейс выглядел аккуратнее и чётче на Windows."
                ),
                wraplength=760,
            ).pack(anchor="w", pady=(10, 0))

            reliability = section(tab_advanced, "Надёжность и восстановление")
            maintenance_var = tk.BooleanVar(
                value=bool(self.config_data.get("maintenance_mode", False))
            )
            notifications_var = tk.BooleanVar(
                value=bool(self.config_data.get("desktop_notifications_enabled", True))
            )
            notification_level_var = tk.StringVar(
                value=str(self.config_data.get("desktop_notification_min_level", "info") or "info")
            )
            connectivity_watch_var = tk.BooleanVar(
                value=bool(self.config_data.get("connectivity_watch_enabled", True))
            )
            connectivity_interval_var = tk.StringVar(
                value=str(self.config_data.get("connectivity_watch_interval_seconds", 30))
            )
            watchdog_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_task_watchdog_seconds", 900))
            )
            problem_refresh_var = tk.StringVar(
                value=str(self.config_data.get("problem_center_refresh_seconds", 5))
            )

            ttk.Checkbutton(
                reliability,
                text="Режим обслуживания: не запускать новые задачи Автопилота",
                variable=maintenance_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                reliability,
                text="Показывать важные уведомления Windows через значок в трее",
                variable=notifications_var,
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Label(reliability, text="Минимальный уровень уведомлений Windows:").grid(row=2, column=0, sticky="w", pady=3)
            ttk.Combobox(
                reliability, textvariable=notification_level_var,
                values=("info", "warning", "error"), state="readonly", width=14
            ).grid(row=2, column=1, sticky="w", pady=3)
            ttk.Checkbutton(
                reliability,
                text="Следить за доступностью интернета и автоматически продолжать после восстановления",
                variable=connectivity_watch_var,
            ).grid(row=3, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(reliability, 4, "Проверка соединения каждые, секунд", connectivity_interval_var, "30")
            entry_row(reliability, 5, "Watchdog одной задачи, секунд", watchdog_var, "900")
            entry_row(reliability, 6, "Обновление центра проблем, секунд", problem_refresh_var, "5")
            state_snapshots_var = tk.BooleanVar(
                value=bool(self.config_data.get("state_snapshots_enabled", True))
            )
            state_snapshot_interval_var = tk.StringVar(
                value=str(self.config_data.get("state_snapshot_interval_hours", 6))
            )
            state_snapshot_retention_var = tk.StringVar(
                value=str(self.config_data.get("state_snapshot_retention_count", 10))
            )
            ttk.Checkbutton(
                reliability,
                text="Создавать маленькие снимки состояния программы",
                variable=state_snapshots_var,
            ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(6, 2))
            entry_row(reliability, 8, "Снимок состояния каждые, часов", state_snapshot_interval_var, "6")
            entry_row(reliability, 9, "Хранить последних снимков", state_snapshot_retention_var, "10")
            graceful_update_wait_var = tk.StringVar(
                value=str(self.config_data.get("graceful_update_wait_seconds", 60))
            )
            entry_row(
                reliability, 10,
                "Ожидать текущие задачи перед обновлением, секунд",
                graceful_update_wait_var, "60",
            )
            proxy_health_var = tk.BooleanVar(
                value=bool(self.config_data.get("autopilot_proxy_health_enabled", True))
            )
            proxy_health_interval_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_proxy_health_interval_minutes", 15))
            )
            proxy_health_batch_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_proxy_health_batch_size", 4))
            )
            proxy_recovery_accounts_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_proxy_recovery_accounts_per_run", 8))
            )
            system_check_var = tk.BooleanVar(
                value=bool(self.config_data.get("autopilot_system_check_enabled", True))
            )
            system_check_interval_var = tk.StringVar(
                value=str(self.config_data.get("autopilot_system_check_interval_minutes", 20))
            )
            ttk.Checkbutton(
                reliability,
                text="Автопилот: фоновая проверка и восстановление proxy-маршрутов",
                variable=proxy_health_var,
            ).grid(row=11, column=0, columnspan=3, sticky="w", pady=(7, 2))
            entry_row(reliability, 12, "Проверять proxy каждые, минут", proxy_health_interval_var, "15")
            entry_row(reliability, 13, "Proxy за один фоновый проход", proxy_health_batch_var, "4")
            entry_row(reliability, 14, "Маршрутов аккаунтов восстанавливать за проход", proxy_recovery_accounts_var, "8")
            ttk.Checkbutton(
                reliability,
                text="Автопилот: фоновая техническая самопроверка программы",
                variable=system_check_var,
            ).grid(row=15, column=0, columnspan=3, sticky="w", pady=(7, 2))
            entry_row(reliability, 16, "Техническая самопроверка каждые, минут", system_check_interval_var, "20")
            ttk.Label(
                reliability,
                text=(
                    "Если сеть пропала, новые задачи временно не стартуют, уже запланированные остаются в очереди. "
                    "После восстановления соединения работа продолжается автоматически. Watchdog не даёт одной зависшей "
                    "операции навсегда занять слот рабочего пула."
                ),
                wraplength=760,
            ).grid(row=17, column=0, columnspan=3, sticky="w", pady=(6, 0))

            # ----------------------------------------------------------
            # Live account table connection
            # ----------------------------------------------------------
            sheet_general = section(tab_sheets, "Подключение таблицы")
            sheet_sync_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("account_sheet_sync_enabled", True))
            )
            sheet_live_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("account_sheet_live_sync_enabled", True))
            )
            sheet_live_delay_var = tk.StringVar(
                value=str(self.config_data.get("account_sheet_live_sync_delay_seconds", 3))
            )
            sheet_fallback_interval_var = tk.StringVar(
                value=str(self.config_data.get("account_sheet_sync_interval_minutes", 5))
            )
            sheet_include_passwords_var = tk.BooleanVar(
                value=bool(self.config_data.get("account_sheet_include_passwords", False))
            )

            ttk.Checkbutton(
                sheet_general,
                text="Включить синхронизацию таблицы аккаунтов",
                variable=sheet_sync_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
            ttk.Checkbutton(
                sheet_general,
                text="Обновлять почти сразу после изменения аккаунта",
                variable=sheet_live_enabled_var,
            ).grid(row=1, column=0, columnspan=3, sticky="w", pady=3)
            entry_row(
                sheet_general, 2,
                "Задержка live-обновления, секунд",
                sheet_live_delay_var, "3",
            )
            entry_row(
                sheet_general, 3,
                "Резервная полная проверка, минут",
                sheet_fallback_interval_var, "5",
            )
            ttk.Checkbutton(
                sheet_general,
                text="Выгружать сохранённый пароль 2FA",
                variable=sheet_include_passwords_var,
            ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(7, 2))
            ttk.Label(
                sheet_general,
                text=(
                    "При live-синхронизации изменения аккаунта собираются несколько секунд в одну пачку и затем "
                    "отправляются в подключённую таблицу. Google Sheets можно держать открытой в браузере и наблюдать "
                    "изменения практически сразу. Пароль 2FA при включённой галочке хранится в таблице открытым текстом."
                ),
                wraplength=760,
            ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(7, 0))

            sheet_excel = section(tab_sheets, "Excel (.xlsx)")
            sheet_excel_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("account_sheet_excel_enabled", False))
            )
            sheet_excel_path_var = tk.StringVar(
                value=str(self.config_data.get("account_sheet_excel_path", "") or "")
            )
            sheet_excel_name_var = tk.StringVar(
                value=str(self.config_data.get("account_sheet_excel_sheet_name", "Аккаунты") or "Аккаунты")
            )
            ttk.Checkbutton(
                sheet_excel,
                text="Синхронизировать с Excel",
                variable=sheet_excel_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 7))
            ttk.Label(sheet_excel, text="Файл .xlsx:").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=5)
            ttk.Entry(sheet_excel, textvariable=sheet_excel_path_var).grid(row=1, column=1, sticky="ew", pady=5)
            sheet_excel.columnconfigure(1, weight=1)

            def browse_sheet_excel():
                current = sheet_excel_path_var.get().strip()
                chosen = filedialog.asksaveasfilename(
                    parent=win,
                    title="Подключить Excel-файл",
                    defaultextension=".xlsx",
                    filetypes=[("Excel", "*.xlsx")],
                    initialfile=Path(current).name if current else "telegram_accounts.xlsx",
                    initialdir=str(Path(current).parent) if current else str(BASE_DIR),
                )
                if chosen:
                    sheet_excel_path_var.set(chosen)
                    sheet_excel_enabled_var.set(True)

            ttk.Button(
                sheet_excel, text="Выбрать…", command=browse_sheet_excel
            ).grid(row=1, column=2, sticky="ew", padx=(8, 0), pady=5)
            ttk.Label(sheet_excel, text="Лист:").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=5)
            ttk.Entry(sheet_excel, textvariable=sheet_excel_name_var, width=28).grid(row=2, column=1, sticky="w", pady=5)
            ttk.Label(
                sheet_excel,
                text=(
                    "Файл обновляется автоматически в фоне. Если настольный Excel заблокировал открытый файл для записи, "
                    "программа не ломает его — запишет изменения при следующей попытке после освобождения файла."
                ),
                wraplength=760,
            ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(7, 0))

            sheet_google = section(tab_sheets, "Google Sheets")
            sheet_google_enabled_var = tk.BooleanVar(
                value=bool(self.config_data.get("account_sheet_google_enabled", False))
            )
            sheet_google_credentials_var = tk.StringVar(
                value=str(self.config_data.get("account_sheet_google_credentials_path", "") or "")
            )
            sheet_google_url_var = tk.StringVar(
                value=str(self.config_data.get("account_sheet_google_url", "") or "")
            )
            sheet_google_worksheet_var = tk.StringVar(
                value=str(self.config_data.get("account_sheet_google_worksheet", "Аккаунты") or "Аккаунты")
            )
            sheet_google_email_var = tk.StringVar(value="")

            ttk.Checkbutton(
                sheet_google,
                text="Синхронизировать с Google Sheets",
                variable=sheet_google_enabled_var,
            ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 7))
            ttk.Label(sheet_google, text="Service account JSON:").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=5)
            ttk.Entry(sheet_google, textvariable=sheet_google_credentials_var).grid(row=1, column=1, sticky="ew", pady=5)
            sheet_google.columnconfigure(1, weight=1)

            def refresh_sheet_google_email():
                email = self.account_sheet_sync.google_service_account_email(
                    sheet_google_credentials_var.get()
                )
                sheet_google_email_var.set(email or "email не найден")

            def browse_sheet_google_credentials():
                chosen = filedialog.askopenfilename(
                    parent=win,
                    title="Service account JSON",
                    filetypes=[("JSON", "*.json"), ("Все файлы", "*.*")],
                )
                if chosen:
                    sheet_google_credentials_var.set(chosen)
                    sheet_google_enabled_var.set(True)
                    refresh_sheet_google_email()

            ttk.Button(
                sheet_google, text="Выбрать…", command=browse_sheet_google_credentials
            ).grid(row=1, column=2, sticky="ew", padx=(8, 0), pady=5)
            ttk.Label(sheet_google, text="Ссылка / ID таблицы:").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=5)
            ttk.Entry(sheet_google, textvariable=sheet_google_url_var).grid(row=2, column=1, columnspan=2, sticky="ew", pady=5)
            ttk.Label(sheet_google, text="Лист:").grid(row=3, column=0, sticky="w", padx=(0, 10), pady=5)
            ttk.Entry(sheet_google, textvariable=sheet_google_worksheet_var, width=28).grid(row=3, column=1, sticky="w", pady=5)
            ttk.Label(sheet_google, text="Email для доступа:").grid(row=4, column=0, sticky="w", padx=(0, 10), pady=5)
            ttk.Entry(
                sheet_google, textvariable=sheet_google_email_var, state="readonly"
            ).grid(row=4, column=1, sticky="ew", pady=5)
            ttk.Button(
                sheet_google, text="Обновить email", command=refresh_sheet_google_email
            ).grid(row=4, column=2, sticky="ew", padx=(8, 0), pady=5)
            ttk.Label(
                sheet_google,
                text=(
                    "Откройте нужную Google-таблицу → «Поделиться» → добавьте этот email как редактора. "
                    "После сохранения настроек приложение само поддерживает строки аккаунтов в актуальном состоянии; "
                    "лист больше не очищается целиком при каждом обновлении."
                ),
                wraplength=760,
            ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(7, 0))
            refresh_sheet_google_email()

            sheet_status = section(tab_sheets, "Как это работает")
            ttk.Label(
                sheet_status,
                text=(
                    "Это именно подключение, а не разовый экспорт. Добавился аккаунт, изменились username/ФИО/статус/"
                    "2FA/прокси/Health, аккаунт был удалён — после короткой задержки соответствующая строка обновляется. "
                    "История удалённых аккаунтов остаётся. Столбец «Комментарий» не перезаписывается программой."
                ),
                wraplength=760,
            ).pack(anchor="w")

            def save():
                def integer(value, label, minimum=0):
                    try:
                        result = int(str(value).strip())
                    except (TypeError, ValueError):
                        raise ValueError(f"«{label}» должно быть целым числом.")
                    if result < minimum:
                        raise ValueError(f"«{label}» должно быть не меньше {minimum}.")
                    return result

                def positive_number(value, label):
                    try:
                        result = float(str(value).strip().replace(",", "."))
                    except (TypeError, ValueError):
                        raise ValueError(f"«{label}» должно быть числом.")
                    if result <= 0:
                        raise ValueError(f"«{label}» должно быть больше нуля.")
                    return result

                def nonnegative_number(value, label):
                    try:
                        result = float(str(value).strip().replace(",", "."))
                    except (TypeError, ValueError):
                        raise ValueError(f"«{label}» должно быть числом.")
                    if result < 0:
                        raise ValueError(f"«{label}» не может быть отрицательным.")
                    return result

                try:
                    ui_font_size = integer(ui_font_size_var.get(), "Размер шрифта интерфейса", 10)
                    ui_scale_percent = integer(ui_scale_percent_var.get(), "Масштаб интерфейса", 90)
                    connectivity_interval = integer(
                        connectivity_interval_var.get(), "Интервал проверки соединения", 10
                    )
                    watchdog_seconds = integer(
                        watchdog_var.get(), "Watchdog задачи", 60
                    )
                    problem_refresh_seconds = integer(
                        problem_refresh_var.get(), "Обновление центра проблем", 2
                    )
                    state_snapshot_interval = integer(
                        state_snapshot_interval_var.get(), "Интервал снимка состояния", 1
                    )
                    state_snapshot_retention = integer(
                        state_snapshot_retention_var.get(), "Количество снимков состояния", 2
                    )
                    graceful_update_wait = integer(
                        graceful_update_wait_var.get(), "Ожидание задач перед обновлением", 10
                    )
                    proxy_health_interval = integer(
                        proxy_health_interval_var.get(), "Интервал фоновой проверки proxy", 2
                    )
                    proxy_health_batch = integer(
                        proxy_health_batch_var.get(), "Proxy за фоновый проход", 1
                    )
                    proxy_recovery_accounts = integer(
                        proxy_recovery_accounts_var.get(), "Маршрутов аккаунтов за фоновый проход", 1
                    )
                    system_check_interval = integer(
                        system_check_interval_var.get(), "Интервал технической самопроверки", 5
                    )
                    if proxy_health_interval > 1440 or system_check_interval > 1440:
                        raise ValueError("Интервал фоновой проверки не может быть больше 1440 минут.")
                    if proxy_health_batch > 50:
                        raise ValueError("За один проход нельзя проверять больше 50 proxy.")
                    if proxy_recovery_accounts > 100:
                        raise ValueError("За один проход нельзя восстанавливать больше 100 маршрутов аккаунтов.")
                    if graceful_update_wait > 300:
                        raise ValueError("Ожидание задач перед обновлением не может быть больше 300 секунд.")
                    if state_snapshot_interval > 168:
                        raise ValueError("Интервал снимка состояния не может быть больше 168 часов.")
                    if state_snapshot_retention > 50:
                        raise ValueError("Нельзя хранить больше 50 снимков состояния.")
                    if connectivity_interval > 600:
                        raise ValueError("Интервал проверки соединения не может быть больше 600 секунд.")
                    if watchdog_seconds > 7200:
                        raise ValueError("Watchdog задачи не может быть больше 7200 секунд.")
                    if problem_refresh_seconds > 60:
                        raise ValueError("Обновление центра проблем не может быть больше 60 секунд.")
                    sheet_live_delay = integer(
                        sheet_live_delay_var.get(), "Live-синхронизация таблицы", 1
                    )
                    if sheet_live_delay > 60:
                        raise ValueError("Задержка live-синхронизации должна быть от 1 до 60 секунд.")
                    sheet_fallback_interval = integer(
                        sheet_fallback_interval_var.get(), "Резервная синхронизация таблицы", 1
                    )
                    if sheet_fallback_interval > 1440:
                        raise ValueError("Резервная синхронизация таблицы должна быть от 1 до 1440 минут.")
                    if sheet_excel_enabled_var.get() and not sheet_excel_path_var.get().strip():
                        raise ValueError("Для Excel выберите файл .xlsx.")
                    if sheet_google_enabled_var.get():
                        if not sheet_google_credentials_var.get().strip():
                            raise ValueError("Для Google Sheets выберите service account JSON.")
                        if not sheet_google_url_var.get().strip():
                            raise ValueError("Для Google Sheets вставьте ссылку или ID таблицы.")
                    if ui_scale_percent > 150:
                        raise ValueError("«Масштаб интерфейса» должен быть не больше 150.")
                    try:
                        autopilot_window_start = datetime.strptime(autopilot_window_start_var.get().strip(), "%H:%M").strftime("%H:%M")
                        autopilot_window_end = datetime.strptime(autopilot_window_end_var.get().strip(), "%H:%M").strftime("%H:%M")
                    except ValueError:
                        raise ValueError("Рабочее окно должно быть в формате ЧЧ:ММ, например 12:00 и 20:00.")
                    profile_days = integer(profile_days_var.get(), "Срок оформления профиля", 0)
                    auto_2fa_days = integer(ap_2fa_days_var.get(), "Срок установки 2FA", 0)
                    auto_2fa_retry = nonnegative_number(ap_2fa_retry_var.get(), "Повтор 2FA")
                    session_guard_days = nonnegative_number(session_guard_days_var.get(), "Session Guard — срок повторной проверки")
                    session_guard_watch_interval = nonnegative_number(session_guard_watch_interval_var.get(), "Session Guard — интервал до контрольного срока")
                    session_guard_protected_interval = nonnegative_number(session_guard_protected_interval_var.get(), "Session Guard — интервал после защиты")
                    session_guard_error_retry = nonnegative_number(session_guard_error_retry_var.get(), "Session Guard — повтор после ошибки")
                    session_guard_prompt_cooldown = nonnegative_number(session_guard_prompt_cooldown_var.get(), "Session Guard — повтор окна риска")
                    presence_start_days = integer(
                        presence_start_days_var.get(), "Начало поддержания статуса", 0
                    )
                    presence_interval_days = nonnegative_number(
                        presence_interval_days_var.get(), "Интервал поддержания статуса"
                    )
                    presence_online_seconds = nonnegative_number(
                        presence_online_seconds_var.get(), "Время статуса онлайн"
                    )
                    proxy_sticky_default = integer(proxy_sticky_default_var.get(), "Sticky-период proxy", 0)
                    proxy_parallel_default = integer(proxy_parallel_default_var.get(), "Одновременно активных аккаунтов на proxy", 1)
                    proxy_accounts_default = integer(proxy_accounts_default_var.get(), "Аккаунтов на proxy", 1)
                    proxy_test_timeout = integer(proxy_timeout_var.get(), "Таймаут проверки proxy", 1)
                    proxy_identity_timeout = integer(
                        proxy_identity_timeout_var.get(), "Таймаут проверки фактического IP/GEO", 1
                    )
                    proxy_identity_ttl = integer(proxy_identity_ttl_var.get(), "Интервал проверки IP аккаунта", 0)
                    proxy_unique_attempts = integer(proxy_unique_attempts_var.get(), "Попытки уникального Sticky-IP", 1)
                    health_start_delay = integer(health_start_delay_var.get(), "Задержка первой проверки", 0)
                    health_interval = positive_number(health_interval_var.get(), "Интервал проверок")
                    spam_interval = positive_number(spam_interval_var.get(), "Интервал SpamBot")
                    spam_timeout = integer(spam_timeout_var.get(), "Таймаут SpamBot", 5)
                    adaptation_days = integer(adaptation_days_var.get(), "Продолжительность адаптации", 1)
                    adaptation_checkpoints = integer(
                        adaptation_checkpoints_var.get(), "Контрольные точки адаптации", 1
                    )
                    adaptation_interval = nonnegative_number(
                        adaptation_interval_var.get(), "Интервал адаптации"
                    )
                    backup_interval = positive_number(backup_interval_var.get(), "Интервал резервных копий")
                    backup_retention = integer(backup_retention_var.get(), "Количество резервных копий", 1)
                    backup_retention_days = integer(
                        backup_retention_days_var.get(), "Срок хранения backup", 0
                    )
                    quarantine_retention_days = integer(
                        quarantine_retention_days_var.get(), "Срок хранения Корзины", 0
                    )
                    runtime_housekeeping_interval = positive_number(runtime_housekeeping_interval_var.get(), "Интервал housekeeping")
                    runtime_ram_warning = integer(runtime_ram_warning_var.get(), "Порог RAM", 0)
                    runtime_log_max = positive_number(runtime_log_max_var.get(), "Размер log")
                    runtime_log_backups = integer(runtime_log_backups_var.get(), "Количество log-копий", 1)
                    runtime_ai_ttl = nonnegative_number(runtime_ai_ttl_var.get(), "TTL AI-кеша")
                    runtime_ai_max = integer(runtime_ai_max_var.get(), "Максимум AI-диалогов в RAM", 0)
                    runtime_event_days = integer(runtime_event_days_var.get(), "Срок SQLite событий", 0)
                    runtime_job_days = integer(runtime_job_days_var.get(), "Срок SQLite jobs", 0)
                    runtime_ui_perf = integer(runtime_ui_perf_var.get(), "Порог UI PERF", 0)
                    stop_banned = integer(stop_banned_var.get(), "Порог блокировок", 0)
                    stop_spam = integer(stop_spam_var.get(), "Порог SpamBot", 0)
                    stop_flood = integer(stop_flood_var.get(), "Порог FloodWait", 0)
                    stop_proxy = integer(stop_proxy_var.get(), "Порог ошибок proxy", 0)
                    ai_delay_min = integer(ai_delay_min_var.get(), "Минимальная задержка AI", 0)
                    ai_delay_max = integer(ai_delay_max_var.get(), "Максимальная задержка AI", 0)
                    ai_window = integer(ai_window_var.get(), "Окно лимита AI", 1)
                    ai_replies = integer(ai_replies_var.get(), "Ответов за окно", 1)
                    ai_history = integer(ai_history_var.get(), "Сообщений истории", 0)
                    ai_typing_read_min = integer(ai_typing_read_min_var.get(), "Минимальная пауза чтения AI", 0)
                    ai_typing_read_max = integer(ai_typing_read_max_var.get(), "Максимальная пауза чтения AI", 0)
                    ai_typing_cps = integer(ai_typing_cps_var.get(), "Скорость набора AI", 1)
                    ai_typing_min = integer(ai_typing_min_var.get(), "Минимальное время typing AI", 0)
                    ai_typing_max = integer(ai_typing_max_var.get(), "Максимальное время typing AI", 0)
                    if ai_typing_read_max < ai_typing_read_min:
                        raise ValueError("Максимальная пауза чтения не может быть меньше минимальной.")
                    if ai_typing_max < ai_typing_min:
                        raise ValueError("Максимальное время «печатает…» не может быть меньше минимального.")
                    if ai_typing_cps > 50:
                        raise ValueError("Скорость набора должна быть от 1 до 50 символов/сек.")
                    ai_max_output_tokens = integer(ai_max_output_tokens_var.get(), "Максимум токенов ответа AI", 16)
                    if ai_max_output_tokens > 512:
                        raise ValueError("«Максимум токенов ответа AI» должен быть не больше 512.")
                    ai_request_timeout = integer(ai_request_timeout_var.get(), "Таймаут облачного AI", 3)
                    if ai_request_timeout > 120:
                        raise ValueError("«Таймаут облачного AI» должен быть не больше 120 секунд.")
                    ai_local_timeout = integer(ai_local_timeout_var.get(), "Таймаут локального AI", 2)
                    if ai_local_timeout > 30:
                        raise ValueError("«Таймаут локального AI» должен быть не больше 30 секунд.")
                    ai_paid_input_price = nonnegative_number(ai_paid_input_price_var.get(), "Цена input fallback")
                    ai_paid_output_price = nonnegative_number(ai_paid_output_price_var.get(), "Цена output fallback")
                    ai_monthly_budget = nonnegative_number(ai_monthly_budget_var.get(), "Месячный AI-бюджет")
                    ai_custom_input_price = nonnegative_number(ai_custom_input_price_var.get(), "Custom input price")
                    ai_custom_output_price = nonnegative_number(ai_custom_output_price_var.get(), "Custom output price")
                    ai_managed_start_days = integer(ai_managed_start_days_var.get(), "Возраст начала общения", 0)
                    ai_managed_daily_min = integer(ai_managed_daily_min_var.get(), "Минимум AI↔AI сообщений в день", 1)
                    ai_managed_daily_max = integer(ai_managed_daily_max_var.get(), "Максимум AI↔AI сообщений в день", 1)
                    ai_managed_turns_min = integer(ai_managed_turns_min_var.get(), "Минимум реплик AI↔AI", 2)
                    ai_managed_turns_max = integer(ai_managed_turns_max_var.get(), "Максимум реплик AI↔AI", 2)
                    ai_managed_cooldown_min = integer(ai_managed_cooldown_min_var.get(), "Минимальная пауза AI↔AI", 0)
                    ai_managed_cooldown_max = integer(ai_managed_cooldown_max_var.get(), "Максимальная пауза AI↔AI", 0)
                    ai_managed_max_pairs = integer(ai_managed_max_pairs_var.get(), "Максимум активных AI↔AI пар", 1)
                    if ai_managed_daily_max < ai_managed_daily_min:
                        raise ValueError("Максимум AI↔AI сообщений не может быть меньше минимума.")
                    if ai_managed_turns_max < ai_managed_turns_min:
                        raise ValueError("Максимум реплик AI↔AI не может быть меньше минимума.")
                    if ai_managed_cooldown_max < ai_managed_cooldown_min:
                        raise ValueError("Максимальная пауза AI↔AI не может быть меньше минимальной.")
                    profile_retry = nonnegative_number(profile_retry_var.get(), "Повтор оформления")
                    username_attempts = integer(username_attempts_var.get(), "Попыток username", 1)
                    female_percent = integer(female_percent_var.get(), "Женских профилей", 0)
                    contact_start_days = integer(contact_start_days_var.get(), "Старт контактов", 0)
                    contact_daily_min = integer(contact_daily_min_var.get(), "Минимум контактов в день", 1)
                    contact_daily_max = integer(contact_daily_max_var.get(), "Максимум контактов в день", 1)
                    contact_delay_min = float(str(contact_delay_min_var.get()).strip().replace(",", "."))
                    contact_delay_max = float(str(contact_delay_max_var.get()).strip().replace(",", "."))
                    if contact_delay_min < 0 or contact_delay_max < 0:
                        raise ValueError("Паузы очереди контактов не могут быть отрицательными.")
                    contact_attempts = integer(contact_attempts_var.get(), "Попытки очереди контактов", 1)
                    scheduler_tick = nonnegative_number(scheduler_tick_var.get(), "Частота проверки расписания")
                    batch_size = integer(batch_size_var.get(), "Параллельные операции", 1)
                    session_cooldown_min = nonnegative_number(session_cooldown_min_var.get(), "Минимальная пауза Session между задачами")
                    session_cooldown_max = nonnegative_number(session_cooldown_max_var.get(), "Максимальная пауза Session между задачами")
                    startup_delay = nonnegative_number(startup_delay_var.get(), "Задержка восстановления Автопилота")
                    schedule_spread = nonnegative_number(schedule_spread_var.get(), "Шаг распределения стартов")
                    priority_aging = nonnegative_number(priority_aging_var.get(), "Шаг защиты очереди от ожидания")
                    priority_boost = nonnegative_number(priority_boost_var.get(), "Максимальный бонус приоритета")
                    worker_shutdown = nonnegative_number(worker_shutdown_var.get(), "Ожидание активных задач при остановке")
                    if priority_aging > 240:
                        raise ValueError("Шаг защиты очереди не может быть больше 240 минут.")
                    if priority_boost > 30:
                        raise ValueError("Максимальный бонус приоритета не может быть больше 30.")
                    if worker_shutdown > 300:
                        raise ValueError("Ожидание активных задач при остановке не может быть больше 300 секунд.")
                    if startup_delay > 600:
                        raise ValueError("Задержка восстановления Автопилота не может быть больше 600 секунд.")
                    if schedule_spread > 3600:
                        raise ValueError("Шаг распределения стартов не может быть больше 3600 секунд.")
                    if session_cooldown_min > 10 or session_cooldown_max > 10:
                        raise ValueError("Короткая пауза Session между задачами не может быть больше 10 секунд.")
                    if session_cooldown_max < session_cooldown_min:
                        raise ValueError("Максимальная пауза Session не может быть меньше минимальной.")
                    group_join_start_days = nonnegative_number(group_join_start_days_var.get(), "Группы — возраст старта")
                    group_join_daily_min = integer(group_join_daily_min_var.get(), "Группы — минимум вступлений", 0)
                    group_join_daily_max = integer(group_join_daily_max_var.get(), "Группы — максимум вступлений", 0)
                    group_join_attempts = integer(group_join_attempts_var.get(), "Группы — максимум попыток", 0)
                    group_join_max_per_group = integer(group_join_max_per_group_var.get(), "Группы — аккаунтов на группу", 0)
                    group_join_delay_min = nonnegative_number(group_join_delay_min_var.get(), "Группы — минимальная пауза Session")
                    group_join_delay_max = nonnegative_number(group_join_delay_max_var.get(), "Группы — максимальная пауза Session")
                    group_join_global_delay = nonnegative_number(group_join_global_delay_var.get(), "Группы — пауза между аккаунтами")
                    group_join_already_pause = nonnegative_number(group_join_already_pause_var.get(), "Группы — пауза Already")
                    group_join_request_pause = nonnegative_number(group_join_request_pause_var.get(), "Группы — пауза заявки")
                    group_join_error_pause = nonnegative_number(group_join_error_pause_var.get(), "Группы — пауза ошибки")
                    group_join_approval_retry = nonnegative_number(group_join_approval_retry_var.get(), "Группы — повтор заявки")
                    group_join_error_retry = nonnegative_number(group_join_error_retry_var.get(), "Группы — повтор ошибки")
                    group_join_flood_extra = nonnegative_number(group_join_flood_extra_var.get(), "Группы — добавка FloodWait")
                    group_join_parallel = integer(group_join_parallel_var.get(), "Группы — параллельные join-задачи", 0)
                    group_join_discover_min = integer(
                        group_join_discover_min_var.get(), "Группы — минимум участников", 0
                    )
                    group_join_discover_max = integer(
                        group_join_discover_max_var.get(), "Группы — максимум участников", 0
                    )
                    group_join_discover_cooldown = integer(
                        group_join_discover_cooldown_var.get(), "Группы — пауза самостоятельного поиска", 60
                    )
                    group_join_discover_queries = [
                        part.strip()
                        for part in re.split(r"[,\n;]+", group_join_discover_queries_var.get())
                        if part.strip()
                    ][:20]
                    if group_join_discover_max and group_join_discover_max < group_join_discover_min:
                        raise ValueError("Максимум участников найденной группы не может быть меньше минимума.")
                    if bool(group_join_discover_var.get()) and not group_join_discover_queries:
                        raise ValueError("Для самостоятельного поиска групп укажите хотя бы одну тему.")
                    if group_join_daily_max < group_join_daily_min:
                        raise ValueError("Максимум вступлений в группы не может быть меньше минимума.")
                    if group_join_delay_max < group_join_delay_min:
                        raise ValueError("Максимальная пауза между вступлениями не может быть меньше минимальной.")
                    group_read_daily_min = integer(group_read_daily_min_var.get(), "Чтение групп — минимум посещений", 0)
                    group_read_daily_max = integer(group_read_daily_max_var.get(), "Чтение групп — максимум посещений", 0)
                    group_read_messages_min = integer(group_read_messages_min_var.get(), "Чтение групп — минимум сообщений", 0)
                    group_read_messages_max = integer(group_read_messages_max_var.get(), "Чтение групп — максимум сообщений", 0)
                    group_read_view_min = nonnegative_number(group_read_view_min_var.get(), "Чтение групп — минимальное время просмотра")
                    group_read_view_max = nonnegative_number(group_read_view_max_var.get(), "Чтение групп — максимальное время просмотра")
                    group_read_view_base = nonnegative_number(group_read_view_base_var.get(), "Чтение групп — базовое время просмотра")
                    group_read_chars_per_second = nonnegative_number(group_read_chars_per_second_var.get(), "Чтение групп — скорость чтения")
                    group_read_media_seconds = nonnegative_number(group_read_media_seconds_var.get(), "Чтение групп — время на медиа")
                    group_read_first_delay = nonnegative_number(group_read_first_delay_var.get(), "Чтение групп — задержка после вступления")
                    group_read_delay_min = nonnegative_number(group_read_delay_min_var.get(), "Чтение групп — минимальная пауза Session")
                    group_read_delay_max = nonnegative_number(group_read_delay_max_var.get(), "Чтение групп — максимальная пауза Session")
                    group_read_global_delay = nonnegative_number(group_read_global_delay_var.get(), "Чтение групп — пауза между аккаунтами")
                    group_read_error_retry = nonnegative_number(group_read_error_retry_var.get(), "Чтение групп — повтор ошибки")
                    group_read_no_new_retry = nonnegative_number(group_read_no_new_retry_var.get(), "Чтение групп — повтор проверки без новых сообщений")
                    group_read_flood_extra = nonnegative_number(group_read_flood_extra_var.get(), "Чтение групп — добавка FloodWait")
                    group_read_parallel = integer(group_read_parallel_var.get(), "Чтение групп — параллельные read-задачи", 0)
                    if group_read_daily_max < group_read_daily_min:
                        raise ValueError("Максимум посещений групп не может быть меньше минимума.")
                    if group_read_messages_max < group_read_messages_min:
                        raise ValueError("Максимум сообщений за чтение не может быть меньше минимума.")
                    if group_read_view_max < group_read_view_min:
                        raise ValueError("Максимальное время просмотра чата не может быть меньше минимального.")
                    if bool(group_read_dynamic_view_var.get()) and group_read_chars_per_second <= 0:
                        raise ValueError("При динамическом времени скорость чтения должна быть больше 0 символов/сек.")
                    if group_read_delay_max < group_read_delay_min:
                        raise ValueError("Максимальная пауза между чтениями не может быть меньше минимальной.")
                    raw_group_links = [line.strip() for line in group_links_text.get("1.0", "end").splitlines() if line.strip()]
                    normalized_group_links = []
                    invalid_group_links = []
                    seen_group_links = set()
                    for raw_link in raw_group_links:
                        item = normalize_group_target(raw_link)
                        if item is None:
                            invalid_group_links.append(raw_link)
                            continue
                        if item["key"] not in seen_group_links:
                            seen_group_links.add(item["key"])
                            normalized_group_links.append(item["display"])
                    if invalid_group_links:
                        sample = "\n".join(invalid_group_links[:8])
                        raise ValueError(f"Не удалось распознать ссылки групп ({len(invalid_group_links)}):\n{sample}")
                except ValueError as exc:
                    return messagebox.showerror("Ошибка настроек", str(exc), parent=win)
                if female_percent > 100:
                    return messagebox.showerror(
                        "Ошибка настроек", "Процент женских профилей должен быть от 0 до 100.", parent=win
                    )
                if contact_daily_max < contact_daily_min:
                    return messagebox.showerror(
                        "Ошибка настроек", "Максимум добавлений в контакты не может быть меньше минимума.", parent=win
                    )
                if contact_delay_max < contact_delay_min:
                    return messagebox.showerror(
                        "Ошибка настроек", "Максимальная пауза контактов не может быть меньше минимальной.", parent=win
                    )
                if batch_size > 100:
                    return messagebox.showerror(
                        "Ошибка настроек", "Максимум одновременных операций должен быть от 1 до 100.", parent=win
                    )
                if safe_adaptation_var.get() and not spam_enabled_var.get():
                    return messagebox.showerror(
                        "Несовместимые настройки",
                        "Для безопасной адаптации должна быть включена проверка официального @SpamBot.",
                        parent=win,
                    )

                ai_url = ai_url_var.get().strip()
                ai_local_url = ai_local_url_var.get().strip()
                ai_paid_url = ai_paid_url_var.get().strip()
                for label, value in (
                    ("Custom URL AI", ai_url),
                    ("Ollama URL", ai_local_url),
                    ("Fallback URL", ai_paid_url),
                ):
                    if value and not value.lower().startswith(("https://", "http://")):
                        return messagebox.showerror(
                            "Ошибка настроек", f"{label} должен начинаться с https:// или http://.", parent=win
                        )
                selected_discovery_label = discovery_proxy_var.get()
                selected_discovery_id = discovery_proxy_by_label.get(selected_discovery_label, "")
                if selected_discovery_label != no_discovery_proxy and not selected_discovery_id:
                    return messagebox.showerror(
                        "Ошибка настроек",
                        "Выбранный прокси первичной проверки больше не существует.",
                        parent=win,
                    )
                if selected_discovery_id:
                    try:
                        self.auth.discovery_proxy_route(selected_discovery_id)
                    except ValueError as exc:
                        return messagebox.showerror(
                            "Прокси первичной проверки не готов",
                            f"{exc}. Сначала включите и проверьте этот прокси во вкладке «Прокси».",
                            parent=win,
                        )
                new_app_lock_password = app_lock_new_var.get()
                confirm_app_lock_password = app_lock_confirm_var.get()
                if new_app_lock_password or confirm_app_lock_password:
                    if new_app_lock_password != confirm_app_lock_password:
                        return messagebox.showerror(
                            "Пароль программы", "Новый пароль и подтверждение не совпадают.", parent=win
                        )
                    if not new_app_lock_password.strip():
                        return messagebox.showerror(
                            "Пароль программы", "Пароль программы не может быть пустым.", parent=win
                        )
                    if len(new_app_lock_password) < 4:
                        return messagebox.showerror(
                            "Пароль программы", "Используйте минимум 4 символа.", parent=win
                        )

                previous_profile_policy = (
                    bool(self.config_data.get("safe_mode_auto_profile", True)),
                    bool(self.config_data.get("profile_overwrite_existing_name", False)),
                    bool(self.config_data.get("profile_overwrite_existing_bio", False)),
                    bool(self.config_data.get("profile_overwrite_existing_avatar", False)),
                    bool(self.config_data.get("profile_apply_privacy", True)),
                )
                new_profile_policy = (
                    bool(auto_profile_var.get()),
                    bool(overwrite_name_var.get()),
                    bool(overwrite_bio_var.get()),
                    bool(overwrite_avatar_var.get()),
                    bool(apply_privacy_var.get()),
                )
                profile_policy_changed = previous_profile_policy != new_profile_policy
                previous_ai_connection = (
                    str(self.config_data.get("ai_provider_mode", "auto") or "auto"),
                    bool(self.config_data.get("ai_free_openrouter_enabled", True)),
                    str(self.config_data.get("ai_openrouter_api_key", "") or "").strip(),
                    str(self.config_data.get("ai_openrouter_free_model", "openrouter/free") or "").strip(),
                    bool(self.config_data.get("ai_local_enabled", False)),
                    str(self.config_data.get("ai_local_url", "") or "").strip(),
                    str(self.config_data.get("ai_local_model", "") or "").strip(),
                    bool(self.config_data.get("ai_paid_fallback_enabled", False)),
                    str(self.config_data.get("ai_paid_api_key", "") or "").strip(),
                    str(self.config_data.get("ai_paid_api_url", "") or "").strip(),
                    str(self.config_data.get("ai_paid_model", "") or "").strip(),
                    int(self.config_data.get("ai_max_output_tokens", 80) or 80),
                    str(self.config_data.get("ai_api_key", "") or "").strip(),
                    str(self.config_data.get("ai_api_url", "") or "").strip(),
                    str(self.config_data.get("ai_model", "") or "").strip(),
                    str(self.config_data.get("ai_system_prompt", "") or ""),
                )
                new_ai_connection = (
                    ai_mode_labels.get(ai_provider_mode_var.get(), "auto"),
                    bool(ai_free_enabled_var.get()),
                    ai_openrouter_key_var.get().strip(),
                    ai_openrouter_model_var.get().strip() or "openrouter/free",
                    bool(ai_local_enabled_var.get()),
                    ai_local_url,
                    ai_local_model_var.get().strip() or "qwen3:4b",
                    bool(ai_paid_enabled_var.get()),
                    ai_paid_key_var.get().strip(),
                    ai_paid_url,
                    ai_paid_model_var.get().strip() or "gemini-2.5-flash-lite",
                    ai_max_output_tokens,
                    ai_key_var.get().strip(),
                    ai_url,
                    ai_model_var.get().strip() or "openai/gpt-oss-20b",
                    ai_prompt_txt.get("1.0", "end").strip(),
                )
                ai_connection_changed = previous_ai_connection != new_ai_connection

                self.config_data["app_lock_enabled"] = bool(app_lock_enabled_var.get())
                if new_app_lock_password or confirm_app_lock_password:
                    lock_salt, lock_hash = hash_app_lock_password(new_app_lock_password)
                    self.config_data["app_lock_password_salt"] = lock_salt
                    self.config_data["app_lock_password_hash"] = lock_hash
                self.config_data.pop("app_lock_password", None)

                self.config_data["ai_provider_mode"] = ai_mode_labels.get(ai_provider_mode_var.get(), "auto")
                self.config_data["ai_free_openrouter_enabled"] = bool(ai_free_enabled_var.get())
                self.config_data["ai_openrouter_api_key"] = ai_openrouter_key_var.get().strip()
                self.config_data["ai_openrouter_url"] = "https://openrouter.ai/api/v1/chat/completions"
                self.config_data["ai_openrouter_free_model"] = ai_openrouter_model_var.get().strip() or "openrouter/free"
                self.config_data["ai_local_enabled"] = bool(ai_local_enabled_var.get())
                self.config_data["ai_local_url"] = ai_local_url
                self.config_data["ai_local_model"] = ai_local_model_var.get().strip() or "qwen3:4b"
                self.config_data["ai_local_timeout_seconds"] = ai_local_timeout
                self.config_data["ai_paid_fallback_enabled"] = bool(ai_paid_enabled_var.get())
                self.config_data["ai_paid_api_key"] = ai_paid_key_var.get().strip()
                self.config_data["ai_paid_api_url"] = ai_paid_url
                self.config_data["ai_paid_model"] = ai_paid_model_var.get().strip() or "gemini-2.5-flash-lite"
                self.config_data["ai_paid_input_price_per_million"] = ai_paid_input_price
                self.config_data["ai_paid_output_price_per_million"] = ai_paid_output_price
                self.config_data["ai_monthly_budget_usd"] = ai_monthly_budget
                self.config_data["ai_max_output_tokens"] = ai_max_output_tokens
                self.config_data["ai_request_timeout_seconds"] = ai_request_timeout
                self.config_data["ai_custom_input_price_per_million"] = ai_custom_input_price
                self.config_data["ai_custom_output_price_per_million"] = ai_custom_output_price

                self.config_data["ai_api_key"] = ai_key_var.get().strip()
                self.config_data["ai_model"] = ai_model_var.get().strip() or "openai/gpt-oss-20b"
                self.config_data["ai_api_url"] = ai_url
                self.config_data["ai_system_prompt"] = ai_prompt_txt.get("1.0", "end").strip()
                self.config_data["ai_contacts_only"] = True
                self.config_data.pop("ai_allowed_contacts", None)
                self.config_data["ai_reply_delay_min"], self.config_data["ai_reply_delay_max"] = sorted(
                    (ai_delay_min, ai_delay_max)
                )
                self.config_data["ai_reply_window_seconds"] = ai_window
                self.config_data["ai_max_replies_per_window"] = ai_replies
                self.config_data["ai_history_messages"] = ai_history
                self.config_data["ai_typing_enabled"] = bool(ai_typing_enabled_var.get())
                self.config_data["ai_typing_read_delay_min"] = ai_typing_read_min
                self.config_data["ai_typing_read_delay_max"] = ai_typing_read_max
                self.config_data["ai_typing_chars_per_second"] = ai_typing_cps
                self.config_data["ai_typing_min_seconds"] = ai_typing_min
                self.config_data["ai_typing_max_seconds"] = ai_typing_max
                self.config_data["ai_managed_dialogs_enabled"] = bool(ai_managed_enabled_var.get())
                self.config_data["ai_managed_start_days"] = ai_managed_start_days
                self.config_data["ai_managed_daily_min"] = ai_managed_daily_min
                self.config_data["ai_managed_daily_max"] = ai_managed_daily_max
                self.config_data["ai_managed_dialog_turns_min"] = ai_managed_turns_min
                self.config_data["ai_managed_dialog_turns_max"] = ai_managed_turns_max
                self.config_data["ai_managed_pair_cooldown_min_minutes"] = ai_managed_cooldown_min
                self.config_data["ai_managed_pair_cooldown_max_minutes"] = ai_managed_cooldown_max
                self.config_data["ai_managed_max_active_pairs"] = ai_managed_max_pairs
                self.managed_ai_dialogs.configure(
                    daily_min=ai_managed_daily_min,
                    daily_max=ai_managed_daily_max,
                )
                if not self.config_data["ai_managed_dialogs_enabled"]:
                    self.managed_ai_dialogs.finish_all_active("disabled_in_settings")
                self.config_data["test_mode"] = bool(test_mode_var.get())
                self.config_data["test_mode_generate_ai"] = bool(test_generate_ai_var.get())
                self.config_data["theme"] = theme_var.get()
                self.config_data["ui_open_maximized"] = bool(ui_open_maximized_var.get())
                self.config_data["ui_minimize_to_tray_on_close"] = bool(
                    ui_minimize_to_tray_var.get()
                )
                self.config_data["windows_autostart_enabled"] = bool(
                    windows_autostart_var.get()
                )
                self.config_data["maintenance_mode"] = bool(maintenance_var.get())
                self.config_data["desktop_notifications_enabled"] = bool(notifications_var.get())
                self.config_data["desktop_notification_min_level"] = str(notification_level_var.get() or "info")
                self.config_data["connectivity_watch_enabled"] = bool(connectivity_watch_var.get())
                self.config_data["connectivity_watch_interval_seconds"] = connectivity_interval
                self.config_data["autopilot_task_watchdog_seconds"] = watchdog_seconds
                self.config_data["problem_center_refresh_seconds"] = problem_refresh_seconds
                self.config_data["state_snapshots_enabled"] = bool(state_snapshots_var.get())
                self.config_data["state_snapshot_interval_hours"] = state_snapshot_interval
                self.config_data["state_snapshot_retention_count"] = state_snapshot_retention
                self.config_data["graceful_update_wait_seconds"] = graceful_update_wait
                self.config_data["autopilot_proxy_health_enabled"] = bool(proxy_health_var.get())
                self.config_data["autopilot_proxy_health_interval_minutes"] = proxy_health_interval
                self.config_data["autopilot_proxy_health_batch_size"] = proxy_health_batch
                self.config_data["autopilot_proxy_recovery_accounts_per_run"] = proxy_recovery_accounts
                self.config_data["autopilot_system_check_enabled"] = bool(system_check_var.get())
                self.config_data["autopilot_system_check_interval_minutes"] = system_check_interval
                self._maintenance_mode = bool(maintenance_var.get())
                self.config_data["ui_font_size"] = ui_font_size
                self.config_data["ui_scale_percent"] = ui_scale_percent
                self.config_data["account_sheet_sync_enabled"] = bool(sheet_sync_enabled_var.get())
                self.config_data["account_sheet_live_sync_enabled"] = bool(sheet_live_enabled_var.get())
                self.config_data["account_sheet_live_sync_delay_seconds"] = sheet_live_delay
                self.config_data["account_sheet_sync_interval_minutes"] = sheet_fallback_interval
                self.config_data["account_sheet_include_passwords"] = bool(sheet_include_passwords_var.get())
                self.config_data["account_sheet_excel_enabled"] = bool(sheet_excel_enabled_var.get())
                self.config_data["account_sheet_excel_path"] = sheet_excel_path_var.get().strip()
                self.config_data["account_sheet_excel_sheet_name"] = sheet_excel_name_var.get().strip() or "Аккаунты"
                self.config_data["account_sheet_google_enabled"] = bool(sheet_google_enabled_var.get())
                self.config_data["account_sheet_google_credentials_path"] = sheet_google_credentials_var.get().strip()
                self.config_data["account_sheet_google_url"] = sheet_google_url_var.get().strip()
                self.config_data["account_sheet_google_worksheet"] = sheet_google_worksheet_var.get().strip() or "Аккаунты"
                self.ui_open_maximized = bool(ui_open_maximized_var.get())
                self.ui_font_size = ui_font_size
                self.ui_scale_percent = ui_scale_percent

                self.config_data["autopilot_window_start"] = autopilot_window_start
                self.config_data["autopilot_window_end"] = autopilot_window_end
                self.autopilot_scheduler.set_window(
                    autopilot_window_start, autopilot_window_end, reschedule_active=True
                )
                self.config_data["safe_mode_diagnostics_on_start"] = bool(diagnostics_var.get())
                self.config_data["safe_mode_health_on_start"] = bool(autorun_health_var.get())
                self.config_data["safe_mode_auto_ai"] = bool(auto_ai_var.get()) or bool(ai_managed_enabled_var.get())
                self.config_data["session_guard_enabled"] = bool(session_guard_enabled_var.get())
                self.config_data["session_guard_delay_days"] = session_guard_days
                self.config_data["session_guard_check_interval_hours"] = session_guard_watch_interval
                self.config_data["session_guard_protected_check_interval_minutes"] = session_guard_protected_interval
                self.config_data["session_guard_error_retry_minutes"] = session_guard_error_retry
                self.config_data["session_guard_pause_on_risk"] = bool(session_guard_pause_var.get())
                self.config_data["session_guard_auto_prompt"] = bool(session_guard_auto_prompt_var.get())
                self.config_data["session_guard_auto_prompt_cooldown_hours"] = session_guard_prompt_cooldown
                self.config_data["contact_queue_autorun_enabled"] = bool(contact_autorun_enabled_var.get())
                self.config_data["contact_queue_all_active_accounts"] = True
                self.config_data["contact_queue_match_geo"] = bool(contact_match_geo_var.get())
                self.config_data["contact_queue_require_2fa"] = bool(contact_require_2fa_var.get())
                self.config_data["contact_queue_start_days"] = contact_start_days
                self.config_data["contact_queue_daily_min"] = contact_daily_min
                self.config_data["contact_queue_daily_max"] = contact_daily_max
                self.config_data["contact_queue_delay_min_seconds"] = contact_delay_min * 60.0
                self.config_data["contact_queue_delay_max_seconds"] = contact_delay_max * 60.0
                self.config_data["contact_queue_max_attempts"] = contact_attempts
                self.config_data["contact_queue_mode"] = "mutual_managed"
                self.config_data["contact_queue_targets"] = []
                self.contact_queue.daily_min = contact_daily_min
                self.contact_queue.daily_max = contact_daily_max
                self.contact_queue.delay_min_seconds = contact_delay_min * 60.0
                self.contact_queue.delay_max_seconds = contact_delay_max * 60.0
                self.contact_queue.max_attempts = contact_attempts
                self.contact_queue._validate()
                self._sync_contact_queue_accounts(force=True)
                self.config_data["autopilot_scheduler_tick_seconds"] = scheduler_tick
                self.config_data["group_join_enabled"] = bool(group_join_enabled_var.get())
                self.config_data["group_join_start_days"] = group_join_start_days
                self.config_data["group_join_daily_min"] = group_join_daily_min
                self.config_data["group_join_daily_max"] = group_join_daily_max
                self.config_data["group_join_max_attempts_per_day"] = group_join_attempts
                self.config_data["group_join_max_accounts_per_group"] = group_join_max_per_group
                self.config_data["group_join_delay_min_seconds"] = group_join_delay_min
                self.config_data["group_join_delay_max_seconds"] = group_join_delay_max
                self.config_data["group_join_global_delay_seconds"] = group_join_global_delay
                self.config_data["group_join_already_pause_seconds"] = group_join_already_pause
                self.config_data["group_join_request_pause_seconds"] = group_join_request_pause
                self.config_data["group_join_error_pause_seconds"] = group_join_error_pause
                self.config_data["group_join_approval_retry_seconds"] = group_join_approval_retry
                self.config_data["group_join_error_retry_seconds"] = group_join_error_retry
                self.config_data["group_join_floodwait_extra_seconds"] = group_join_flood_extra
                self.config_data["group_join_max_parallel"] = group_join_parallel
                self.config_data["group_join_discover_enabled"] = bool(group_join_discover_var.get())
                self.config_data["group_join_discover_queries"] = group_join_discover_queries
                self.config_data["group_join_discover_min_members"] = group_join_discover_min
                self.config_data["group_join_discover_max_members"] = group_join_discover_max
                self.config_data["group_join_discover_cooldown_minutes"] = group_join_discover_cooldown
                self.config_data["group_join_targets"] = normalized_group_links
                self.group_join_queue.configure(
                    daily_min=group_join_daily_min,
                    daily_max=group_join_daily_max,
                    delay_min_seconds=group_join_delay_min,
                    delay_max_seconds=group_join_delay_max,
                    max_attempts_per_day=group_join_attempts,
                    max_accounts_per_group=group_join_max_per_group,
                    global_delay_seconds=group_join_global_delay,
                    already_pause_seconds=group_join_already_pause,
                    request_pause_seconds=group_join_request_pause,
                    error_pause_seconds=group_join_error_pause,
                    approval_retry_seconds=group_join_approval_retry,
                    error_retry_seconds=group_join_error_retry,
                    floodwait_extra_seconds=group_join_flood_extra,
                )
                self.group_join_queue.replace_targets(normalized_group_links)
                self.config_data["group_read_enabled"] = bool(group_read_enabled_var.get())
                self.config_data["group_read_mark_read"] = bool(group_read_mark_read_var.get())
                self.config_data["group_read_prioritize_unread"] = bool(group_read_prioritize_unread_var.get())
                self.config_data["group_read_skip_without_new"] = bool(group_read_skip_without_new_var.get())
                self.config_data["group_read_daily_min"] = group_read_daily_min
                self.config_data["group_read_daily_max"] = group_read_daily_max
                self.config_data["group_read_messages_min"] = group_read_messages_min
                self.config_data["group_read_messages_max"] = group_read_messages_max
                self.config_data["group_read_dynamic_view_enabled"] = bool(group_read_dynamic_view_var.get())
                self.config_data["group_read_view_min_seconds"] = group_read_view_min
                self.config_data["group_read_view_max_seconds"] = group_read_view_max
                self.config_data["group_read_view_base_seconds"] = group_read_view_base
                self.config_data["group_read_chars_per_second"] = group_read_chars_per_second
                self.config_data["group_read_media_extra_seconds"] = group_read_media_seconds
                self.config_data["group_read_first_delay_seconds"] = group_read_first_delay
                self.config_data["group_read_delay_min_seconds"] = group_read_delay_min
                self.config_data["group_read_delay_max_seconds"] = group_read_delay_max
                self.config_data["group_read_global_delay_seconds"] = group_read_global_delay
                self.config_data["group_read_error_retry_seconds"] = group_read_error_retry
                self.config_data["group_read_no_new_retry_seconds"] = group_read_no_new_retry
                self.config_data["group_read_floodwait_extra_seconds"] = group_read_flood_extra
                self.config_data["group_read_max_parallel"] = group_read_parallel
                self.config_data["ap_batch_size"] = batch_size
                self.config_data["autopilot_session_cooldown_min_seconds"] = session_cooldown_min
                self.config_data["autopilot_session_cooldown_max_seconds"] = session_cooldown_max
                self.config_data["autopilot_resume_after_restart"] = bool(resume_autopilot_var.get())
                self.config_data["autopilot_startup_delay_seconds"] = startup_delay
                self.config_data["autopilot_schedule_spread_seconds"] = schedule_spread
                self.config_data["autopilot_priority_aging_minutes"] = priority_aging
                self.config_data["autopilot_priority_aging_max_boost"] = priority_boost
                self.config_data["autopilot_worker_shutdown_timeout_seconds"] = worker_shutdown
                self.autopilot_scheduler.set_spread_bucket_seconds(schedule_spread)
                self.config_data["safe_adaptation_enabled"] = bool(safe_adaptation_var.get())
                self.config_data["safe_adaptation_days"] = adaptation_days
                self.config_data["safe_adaptation_checkpoints"] = adaptation_checkpoints
                self.config_data["safe_adaptation_interval_hours"] = adaptation_interval
                self.config_data.pop("ap_incubation_enabled", None)
                self.config_data.pop("ap_incubation_days", None)
                self.config_data.pop("safe_mode_cycle_seconds", None)
                self.config_data["safe_mode_auto_profile"] = bool(auto_profile_var.get())
                self.config_data["ap_profile_days"] = profile_days
                self.config_data["profile_retry_minutes"] = profile_retry
                self.config_data["profile_username_attempts"] = username_attempts
                self.config_data["profile_female_percent"] = female_percent
                self.config_data["profile_photos_per_account"] = 1
                self.config_data["profile_phone_visibility"] = phone_visibility_labels[phone_visibility_var.get()]
                self.config_data["profile_overwrite_existing_name"] = bool(overwrite_name_var.get())
                self.config_data["profile_overwrite_existing_bio"] = bool(overwrite_bio_var.get())
                self.config_data["profile_overwrite_existing_avatar"] = bool(overwrite_avatar_var.get())
                self.config_data["profile_apply_privacy"] = bool(apply_privacy_var.get())
                self.config_data["safe_mode_auto_2fa"] = bool(auto_2fa_var.get())
                self.config_data["ap_auto_2fa_days"] = auto_2fa_days
                self.config_data["ap_twofa_retry_minutes"] = auto_2fa_retry
                self.config_data["presence_refresh_enabled"] = bool(presence_enabled_var.get())
                self.config_data["presence_refresh_start_days"] = presence_start_days
                self.config_data["presence_refresh_interval_days"] = presence_interval_days
                self.config_data["presence_online_seconds"] = presence_online_seconds
                self.config_data["presence_last_seen_privacy"] = last_seen_visibility_labels[
                    presence_last_seen_var.get()
                ]
                self.config_data["proxy_auto_assign_by_geo"] = bool(proxy_auto_assign_var.get())
                self.config_data["proxy_require_for_new_accounts"] = bool(proxy_require_new_var.get())
                self.config_data["proxy_discovery_proxy_id"] = selected_discovery_id
                self.config_data["proxy_default_sticky_minutes"] = proxy_sticky_default
                self.config_data["proxy_default_max_parallel"] = proxy_parallel_default
                self.config_data["proxy_default_max_accounts"] = proxy_accounts_default
                self.config_data["proxy_test_timeout_seconds"] = proxy_test_timeout
                self.config_data["proxy_identity_timeout_seconds"] = proxy_identity_timeout
                self.config_data["proxy_require_verified_geo_for_assignment"] = bool(proxy_strict_geo_var.get())
                self.config_data["proxy_disable_on_geo_mismatch"] = bool(proxy_disable_mismatch_var.get())
                self.config_data["proxy_unique_ip_required"] = bool(proxy_unique_ip_var.get())
                self.config_data["proxy_route_identity_ttl_minutes"] = proxy_identity_ttl
                self.config_data["proxy_unique_ip_attempts"] = proxy_unique_attempts
                self.config_data["default_client_type"] = client_type_labels.get(
                    client_type_var.get(), "telegram_android"
                )
                self.config_data["health_check_enabled"] = bool(health_enabled_var.get())
                self.config_data["health_check_on_start"] = bool(health_on_start_var.get())
                self.config_data["health_check_start_delay_seconds"] = health_start_delay
                self.config_data["health_check_interval_hours"] = health_interval
                self.config_data["spam_check_enabled"] = bool(spam_enabled_var.get())
                self.config_data["spam_fail_closed_unknown"] = bool(spam_fail_closed_var.get())
                self.config_data["spam_check_interval_hours"] = spam_interval
                self.config_data["spam_check_timeout_seconds"] = spam_timeout
                self.config_data["backup_enabled"] = bool(backup_enabled_var.get())
                self.config_data["backup_interval_hours"] = backup_interval
                self.config_data["backup_retention_count"] = backup_retention
                self.config_data["backup_retention_days"] = backup_retention_days
                self.config_data["quarantine_retention_days"] = quarantine_retention_days
                self.config_data["runtime_housekeeping_enabled"] = bool(runtime_housekeeping_var.get())
                self.config_data["runtime_housekeeping_interval_minutes"] = runtime_housekeeping_interval
                self.config_data["runtime_ram_warning_mb"] = runtime_ram_warning
                self.config_data["runtime_log_max_mb"] = runtime_log_max
                self.config_data["runtime_log_backup_count"] = runtime_log_backups
                self.config_data["runtime_ai_cache_ttl_hours"] = runtime_ai_ttl
                self.config_data["runtime_ai_cache_max_dialogs"] = runtime_ai_max
                self.config_data["runtime_event_retention_days"] = runtime_event_days
                self.config_data["runtime_job_retention_days"] = runtime_job_days
                self.config_data["ui_perf_log_threshold_ms"] = runtime_ui_perf
                self.config_data["auto_stop_banned_threshold"] = stop_banned
                self.config_data["auto_stop_spam_threshold"] = stop_spam
                self.config_data["auto_stop_floodwait_threshold"] = stop_flood
                self.config_data["auto_stop_proxy_error_threshold"] = stop_proxy
                custom_2fa_pwd = ap_custom_2fa_var.get().strip() or "1"
                self.config_data["ap_custom_2fa_pwd"] = custom_2fa_pwd
                self.config_data.pop("ap_default_bio", None)
                for account in self.config_data.get("accounts", []):
                    if profile_policy_changed and auto_profile_var.get():
                        account["is_packaged"] = False
                        account.pop("profile_retry_after", None)
                    if str(account.get("twoFA", "")) != custom_2fa_pwd:
                        account["twofa_managed"] = False
                        account["twofa_managed_verified"] = False
                    self.update_account_lifecycle(account)
                
                self.persist_config()
                self._sync_windows_autostart_setting(
                    bool(self.config_data.get("windows_autostart_enabled", False))
                )
                self._update_maintenance_ui()
                self._reschedule_connectivity_watch(initial=False)
                self._reschedule_state_snapshot(initial=False)
                self._reschedule_account_sheet_sync(initial=False)
                self._queue_account_sheet_live_sync(delay_seconds=1, force=True)
                if self._safe_mode_running:
                    self._sync_autopilot_schedule()
                self._reschedule_health_check(initial=False)
                self._reschedule_backup(initial=False)
                self._reschedule_storage_retention(initial=True)
                self._reschedule_housekeeping(initial=True)
                ai_was_running = bool(self.auth._ai_responder_running)
                if self._safe_mode_running:
                    if (
                        self.config_data.get("safe_mode_auto_ai", True)
                        and ai_was_running
                        and ai_connection_changed
                    ):
                        self.auth.stop_ai_responder(silent=True)
                        old_ai_future = self.auth._ai_responder_future

                        async def restart_ai_after_settings():
                            try:
                                await self._wait_background_future(old_ai_future, timeout=30)
                            except Exception as exc:
                                self.log(f"⚠️ AI не успел перезапуститься после настроек: {exc}")
                                return
                            if (
                                not self._closing and self._safe_mode_running
                                and self.config_data.get("safe_mode_auto_ai", True)
                            ):
                                self.after(0, lambda: self.auth.start_ai_responder(silent=True))

                        restart_future = bg_worker.submit(restart_ai_after_settings())
                        self._track_background_future("restart_ai_settings", restart_future)
                    elif self.config_data.get("safe_mode_auto_ai", True) and not self.auth._ai_responder_running:
                        ai_started = self.auth.start_ai_responder(silent=True)
                        self._safe_mode_started_ai = self._safe_mode_started_ai or bool(ai_started)
                    elif not self.config_data.get("safe_mode_auto_ai", True) and self.auth._ai_responder_running:
                        self.auth.stop_ai_responder(silent=True)
                elif ai_was_running and ai_connection_changed:
                    self.auth.stop_ai_responder(silent=True)
                    old_ai_future = self.auth._ai_responder_future

                    async def restart_standalone_ai_after_settings():
                        try:
                            await self._wait_background_future(old_ai_future, timeout=30)
                        except Exception as exc:
                            self.log(f"⚠️ AI не успел перезапуститься после настроек: {exc}")
                            return
                        if not self._closing:
                            self.after(0, lambda: self.auth.start_ai_responder(silent=True))

                    restart_future = bg_worker.submit(restart_standalone_ai_after_settings())
                    self._track_background_future("restart_ai_standalone", restart_future)
                self.apply_theme(theme_var.get())
                self._apply_initial_window_state()
                self.refresh_accounts()
                self.log("⚙️ Настройки программы сохранены и применены.")
                self._settings_hub = None
                self._settings_hub_notebook = None
                self._settings_hub_ready = False
                win.destroy()

            def apply_recommended():
                autopilot_window_start_var.set("12:00")
                autopilot_window_end_var.set("20:00")
                theme_var.set("⚡ Neon Pulse")
                ui_open_maximized_var.set(True)
                ui_minimize_to_tray_var.set(True)
                windows_autostart_var.set(False)
                maintenance_var.set(False)
                notifications_var.set(True)
                notification_level_var.set("info")
                connectivity_watch_var.set(True)
                connectivity_interval_var.set("30")
                watchdog_var.set("900")
                problem_refresh_var.set("5")
                state_snapshots_var.set(True)
                state_snapshot_interval_var.set("6")
                state_snapshot_retention_var.set("10")
                graceful_update_wait_var.set("60")
                proxy_health_var.set(True)
                proxy_health_interval_var.set("15")
                proxy_health_batch_var.set("4")
                proxy_recovery_accounts_var.set("8")
                system_check_var.set(True)
                system_check_interval_var.set("20")
                ui_font_size_var.set("11")
                ui_scale_percent_var.set("100")
                diagnostics_var.set(True)
                autorun_health_var.set(True)
                auto_ai_var.set(True)
                safe_adaptation_var.set(True)
                test_mode_var.set(False)
                auto_profile_var.set(True)
                profile_days_var.set("3")
                profile_retry_var.set("60")
                username_attempts_var.set("5")
                female_percent_var.set("50")
                phone_visibility_var.set("Не менять")
                overwrite_name_var.set(False)
                overwrite_bio_var.set(False)
                overwrite_avatar_var.set(False)
                apply_privacy_var.set(True)
                auto_2fa_var.set(True)
                ap_2fa_days_var.set("5")
                ap_2fa_retry_var.set("30")
                ap_custom_2fa_var.set("1")
                presence_enabled_var.set(True)
                presence_start_days_var.set("3")
                presence_interval_days_var.set("3")
                presence_online_seconds_var.set("5")
                presence_last_seen_var.set("Никто")
                proxy_auto_assign_var.set(True)
                proxy_require_new_var.set(False)
                proxy_strict_geo_var.set(True)
                proxy_disable_mismatch_var.set(True)
                proxy_sticky_default_var.set("30")
                proxy_parallel_default_var.set("1")
                proxy_accounts_default_var.set("1")
                proxy_identity_timeout_var.set("12")
                proxy_timeout_var.set("12")
                client_type_var.set("Telegram Android (рекомендуется)")
                health_enabled_var.set(True)
                health_on_start_var.set(True)
                health_start_delay_var.set("60")
                health_interval_var.set("12")
                spam_enabled_var.set(True)
                spam_fail_closed_var.set(True)
                spam_interval_var.set("24")
                spam_timeout_var.set("25")
                adaptation_days_var.set("3")
                adaptation_checkpoints_var.set("3")
                adaptation_interval_var.set("24")
                backup_enabled_var.set(True)
                backup_interval_var.set("24")
                backup_retention_var.set("10")
                backup_retention_days_var.set("7")
                quarantine_retention_days_var.set("7")
                runtime_housekeeping_var.set(True)
                runtime_housekeeping_interval_var.set("60")
                runtime_ram_warning_var.set("1536")
                runtime_log_max_var.set("10")
                runtime_log_backups_var.set("5")
                runtime_ai_ttl_var.set("24")
                runtime_ai_max_var.set("500")
                runtime_event_days_var.set("90")
                runtime_job_days_var.set("30")
                runtime_ui_perf_var.set("100")
                stop_banned_var.set("3")
                stop_spam_var.set("2")
                stop_flood_var.set("5")
                stop_proxy_var.set("5")
                ai_provider_mode_var.set("Авто — сначала бесплатно / локально")
                ai_free_enabled_var.set(True)
                ai_openrouter_model_var.set("openrouter/free")
                ai_local_enabled_var.set(False)
                ai_local_url_var.set("http://127.0.0.1:11434/v1/chat/completions")
                ai_local_model_var.set("qwen3:4b")
                ai_local_timeout_var.set("8")
                ai_paid_enabled_var.set(False)
                ai_paid_url_var.set("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
                ai_paid_model_var.set("gemini-2.5-flash-lite")
                ai_paid_input_price_var.set("0.10")
                ai_paid_output_price_var.set("0.40")
                ai_monthly_budget_var.set("3.0")
                ai_max_output_tokens_var.set("80")
                ai_request_timeout_var.set("20")
                ai_custom_input_price_var.set("0")
                ai_custom_output_price_var.set("0")
                ai_delay_min_var.set("3")
                ai_delay_max_var.set("7")
                ai_window_var.set("600")
                ai_replies_var.set("3")
                ai_history_var.set("6")
                ai_managed_enabled_var.set(False)
                ai_managed_start_days_var.set("7")
                ai_managed_daily_min_var.set("30")
                ai_managed_daily_max_var.set("40")
                ai_managed_turns_min_var.set("4")
                ai_managed_turns_max_var.set("8")
                ai_managed_cooldown_min_var.set("20")
                ai_managed_cooldown_max_var.set("60")
                ai_managed_max_pairs_var.set("5")
                contact_match_geo_var.set(True)
                contact_require_2fa_var.set(True)
                contact_start_days_var.set("6")
                contact_daily_min_var.set("1")
                contact_daily_max_var.set("3")
                contact_delay_min_var.set("30")
                contact_delay_max_var.set("90")
                contact_attempts_var.set("2")
                session_guard_days_var.set("3")
                session_guard_watch_interval_var.set("12")
                session_guard_protected_interval_var.set("15")
                session_guard_error_retry_var.set("30")
                session_guard_prompt_cooldown_var.set("6")
                group_join_enabled_var.set(False)
                group_join_start_days_var.set("7")
                group_join_daily_min_var.set("1")
                group_join_daily_max_var.set("3")
                group_join_attempts_var.set("5")
                group_join_max_per_group_var.set("3")
                group_join_delay_min_var.set("2700")
                group_join_delay_max_var.set("7200")
                group_join_global_delay_var.set("0")
                group_join_already_pause_var.set("0")
                group_join_request_pause_var.set("0")
                group_join_error_pause_var.set("60")
                group_join_approval_retry_var.set("21600")
                group_join_error_retry_var.set("1800")
                group_join_flood_extra_var.set("0")
                group_join_parallel_var.set("3")
                group_join_discover_var.set(False)
                group_join_discover_queries_var.set("чат, общение, новости, знакомства")
                group_join_discover_min_var.set("100")
                group_join_discover_max_var.set("0")
                group_join_discover_cooldown_var.set("360")
                group_read_enabled_var.set(False)
                group_read_mark_read_var.set(True)
                group_read_prioritize_unread_var.set(True)
                group_read_skip_without_new_var.set(True)
                group_read_daily_min_var.set("1")
                group_read_daily_max_var.set("3")
                group_read_messages_min_var.set("5")
                group_read_messages_max_var.set("15")
                group_read_dynamic_view_var.set(True)
                group_read_view_min_var.set("5")
                group_read_view_max_var.set("30")
                group_read_view_base_var.set("2")
                group_read_chars_per_second_var.set("18")
                group_read_media_seconds_var.set("3")
                group_read_first_delay_var.set("300")
                group_read_delay_min_var.set("1800")
                group_read_delay_max_var.set("5400")
                group_read_global_delay_var.set("0")
                group_read_error_retry_var.set("1800")
                group_read_no_new_retry_var.set("600")
                group_read_flood_extra_var.set("0")
                group_read_parallel_var.set("3")
                scheduler_tick_var.set("5")
                batch_size_var.set("10")
                session_cooldown_min_var.set("2")
                session_cooldown_max_var.set("5")
                resume_autopilot_var.set(True)
                startup_delay_var.set("20")
                schedule_spread_var.set("60")
                priority_aging_var.set("15")
                priority_boost_var.set("15")
                worker_shutdown_var.set("30")
                test_generate_ai_var.set(False)

            settings_buttons = ttk.Frame(win)
            settings_buttons.pack(fill="x", padx=15, pady=10)
            ttk.Button(
                settings_buttons,
                text="↺ Подставить рекомендуемые",
                command=apply_recommended
            ).pack(side="left")
            ttk.Button(
                settings_buttons,
                text="💾 Сохранить и применить",
                style="Accent.TButton",
                command=save
            ).pack(side="right", fill="x", expand=True, padx=(10, 0))

            self._settings_hub_notebook = notebook
            self._settings_hub_ready = True
            try:
                loading.destroy()
            except tk.TclError:
                pass
            self._settings_hub_build_after_id = None
            self._ui_perf_end("settings:first_build", build_started)
        self._settings_hub_build_after_id = win.after(1, _build_settings_contents)
        self._ui_perf_end("settings:shell", started)
        return win
    @staticmethod
    def validate_telethon_session_file(path):
        """Reject damaged, empty, or non-Telethon SQLite files before import."""
        source = Path(path).resolve()
        if not source.is_file() or source.suffix.lower() != ".session":
            raise ValueError("ожидается файл Telethon .session")
        try:
            connection = sqlite3.connect(
                source.as_uri() + "?mode=ro", uri=True, timeout=10
            )
        except sqlite3.Error as exc:
            raise ValueError(f"файл не открывается как SQLite: {exc}") from exc
        try:
            result = connection.execute("PRAGMA quick_check").fetchone()
            if not result or str(result[0]).lower() != "ok":
                raise ValueError("проверка целостности SQLite не пройдена")
            table_names = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "sessions" not in table_names:
                raise ValueError("это не Telethon Session: нет таблицы sessions")
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(sessions)")
            }
            if "auth_key" not in columns:
                raise ValueError("таблица sessions имеет неподдерживаемый формат")
            auth_row = connection.execute(
                "SELECT auth_key FROM sessions WHERE auth_key IS NOT NULL LIMIT 1"
            ).fetchone()
            if not auth_row or not auth_row[0]:
                raise ValueError("Session не содержит ключ авторизации")
        except sqlite3.Error as exc:
            raise ValueError(f"ошибка чтения Session: {exc}") from exc
        finally:
            connection.close()
        return True

    @staticmethod
    def _file_sha256(path):
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def import_session_files(self):
        if (
            self._safe_mode_running or self.auth._ai_responder_running
            or self._cleanup_pause_active or self._export_pause_active
        ):
            return messagebox.showinfo(
                "Фоновая работа выполняется",
                "Остановите автопилот и завершите обслуживание перед импортом."
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")
        selected_files = filedialog.askopenfilenames(
            parent=self,
            title="Выберите файлы Telethon Session",
            filetypes=[("Telethon Session", "*.session")]
        )
        if not selected_files:
            return
        imported = 0
        skipped = 0
        errors = []
        unsorted_dir = SESSIONS_DIR / UNSORTED_SESSION_FOLDER
        unsorted_dir.mkdir(parents=True, exist_ok=True)
        for raw_path in selected_files:
            source = Path(raw_path)
            try:
                self.validate_telethon_session_file(source)
            except (OSError, ValueError) as exc:
                skipped += 1
                errors.append(f"{source.name}: {exc}")
                continue
            destination = unsorted_dir / source.name
            if destination.exists():
                try:
                    if self._file_sha256(source) == self._file_sha256(destination):
                        skipped += 1
                        continue
                except OSError as exc:
                    skipped += 1
                    errors.append(f"{source.name}: не удалось сравнить файлы ({exc})")
                    continue
                destination = unsorted_dir / (
                    f"{source.stem}_{uuid.uuid4().hex[:8]}.session"
                )
            temporary = Path(str(destination) + ".importing")
            try:
                shutil.copy2(source, temporary)
                os.replace(temporary, destination)
            except OSError as exc:
                temporary.unlink(missing_ok=True)
                skipped += 1
                errors.append(f"{source.name}: ошибка копирования ({exc})")
                continue
            source_json = source.with_suffix(".json")
            destination_json = destination.with_suffix(".json")
            if source_json.is_file() and not destination_json.exists():
                temporary_json = Path(str(destination_json) + ".importing")
                try:
                    shutil.copy2(source_json, temporary_json)
                    os.replace(temporary_json, destination_json)
                except OSError as exc:
                    temporary_json.unlink(missing_ok=True)
                    errors.append(
                        f"{source_json.name}: Session добавлена, но JSON не скопирован ({exc})"
                    )
            imported += 1
        self.refresh_accounts()
        discovery_note = (
            "Первичное подключение пройдёт через выбранный в настройках прокси."
            if self.config_data.get("proxy_discovery_proxy_id", "")
            else "Для первичного подключения используется обычная политика прокси."
        )
        messagebox.showinfo(
            "Импорт завершён",
            f"Добавлено файлов: {imported}\nПропущено существующих/некорректных: {skipped}\n\n"
            "Новые Session находятся в папке Unsorted и получили статус «Не проверен».\n"
            f"После проверки программа сама определит номер, страну и перенесёт файлы.\n"
            f"{discovery_note}"
            + (("\n\nОшибки:\n" + "\n".join(errors[:8])) if errors else "")
        )

    def import_tdata_dialog(self):
        if not OPENTELE_AVAILABLE:
            return messagebox.showwarning(
                "Компонент TData недоступен",
                "Автоматическая установка дополнительного компонента могла не завершиться. "
                "Перезапустите START.vbs с доступом к интернету."
            )
        if self.config_data.get("proxy_require_for_new_accounts", False):
            return messagebox.showwarning(
                "Импорт TData заблокирован политикой прокси",
                "Конвертер TData создаёт временное прямое соединение. Чтобы не нарушать "
                "fail-closed для новых аккаунтов, этот импорт выключен. Импортируйте готовую "
                "Telethon Session или временно измените политику в настройках прокси."
            )
        if (
            self._safe_mode_running or self.auth._ai_responder_running
            or self._cleanup_pause_active or self._export_pause_active
        ):
            return messagebox.showinfo(
                "Фоновая работа выполняется",
                "Остановите автопилот и завершите обслуживание перед импортом."
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")
        tdata_folder = filedialog.askdirectory(
            parent=self,
            title="Выберите папку tdata Telegram Desktop"
        )
        if not tdata_folder:
            return
        self._submit_unique_background(
            "_tdata_import_running",
            "импорт TData",
            self._import_tdata(Path(tdata_folder))
        )

    async def _import_tdata(self, tdata_folder):
        session_name = f"tdata_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        destination_dir = SESSIONS_DIR / UNSORTED_SESSION_FOLDER
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / f"{session_name}.session"
        client = None
        try:
            self.log(f"📥 Импорт TData из {tdata_folder}...")
            tdesktop = await asyncio.to_thread(TDesktop, str(tdata_folder))
            if not tdesktop.isLoaded():
                raise RuntimeError("Папка tdata не содержит доступной авторизованной учётной записи")
            async with self.auth.global_operation_slot():
                client = await tdesktop.ToTelethon(session=str(destination), flag=UseCurrentSession)
                await client.connect()
                if not await client.is_user_authorized():
                    raise RuntimeError("Полученная Session не авторизована")
                me = await client.get_me()
                if not me:
                    raise RuntimeError("Telegram не вернул данные импортированного аккаунта")
                imported_phone = str(getattr(me, "phone", "") or "")
                imported_phone = f"+{imported_phone}" if imported_phone else ""
                duplicate_account = next(
                    (
                        account for account in self.config_data.get("accounts", [])
                        if str(account.get("telegram_user_id", "")) == str(me.id)
                        or (
                            imported_phone
                            and "".join(filter(str.isdigit, str(account.get("phone", ""))))
                            == "".join(filter(str.isdigit, imported_phone))
                        )
                    ),
                    None,
                )
                if duplicate_account:
                    raise RuntimeError(
                        "Этот Telegram-аккаунт уже есть в базе: "
                        f"{duplicate_account.get('phone') or duplicate_account.get('session')}"
                    )
                imported_country = (
                    detect_country_by_phone(imported_phone)
                    if imported_phone else "🌐 Другое"
                )
                tdata_profile = generate_client_profile(
                    country_name=imported_country,
                    client_type="telegram_desktop",
                    api_pools=self.config_data.get("api_pools", []),
                    source="tdata_import",
                )
                save_json(destination.with_suffix(".json"), {
                    "format": "telegram-account-manager-session-metadata",
                    "version": 3,
                    "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "session_file": destination.name,
                    "phone": imported_phone,
                    "telegram_user_id": str(getattr(me, "id", "") or ""),
                    "country": imported_country,
                    "client_profile": tdata_profile,
                    "api": api_from_client_profile(tdata_profile),
                    "device": fingerprint_from_client_profile(tdata_profile),
                })
            self.audit_event("tdata_imported", details={"session": session_name})
            self.log(f"✅ TData преобразована в Session: {destination.name}")
        except Exception:
            if client and client.is_connected():
                try:
                    await client.disconnect()
                except Exception as disconnect_error:
                    self.log(f"⚠️ Временное TData-соединение не закрылось: {disconnect_error}")
                else:
                    client = None
            for suffix in ("", "-journal", "-wal", "-shm"):
                path = Path(str(destination) + suffix)
                try:
                    if path.is_file():
                        path.unlink()
                except OSError:
                    pass
            try:
                destination.with_suffix(".json").unlink(missing_ok=True)
            except OSError:
                pass
            raise
        finally:
            if client and client.is_connected():
                await client.disconnect()
        self.after(0, self.refresh_accounts)
        self.after(0, lambda: messagebox.showinfo(
            "Импорт TData завершён",
            "Session создана и добавлена со статусом «Не проверен». Запустите проверку базы."
        ))

    def sync_sessions_from_disk(self):
        existing = {a.get("session") for a in self.config_data.get("accounts", [])}
        updated = False
        for s_file in SESSIONS_DIR.rglob("*.session"):
            try:
                s_name = session_reference_from_file(s_file)
            except ValueError as exc:
                self.log(f"⚠️ Session пропущена: {s_file.name}: {exc}")
                continue
            if s_name not in existing:
                canonical_match = re.fullmatch(
                    r"account_(\d{7,15})(?:_[A-Za-z0-9]{1,16})?",
                    Path(s_name).name,
                )
                phone = f"+{canonical_match.group(1)}" if canonical_match else ""
                two_fa_password = ""
                sidecar_data = {}
                json_path = s_file.with_suffix(".json")
                if json_path.exists():
                    try:
                        with open(json_path, "r", encoding="utf-8") as jf:
                            sidecar_data = json.load(jf)
                        if isinstance(sidecar_data, dict):
                            sidecar_phone = str(sidecar_data.get("phone") or "").strip()
                            if sidecar_phone:
                                digits = "".join(char for char in sidecar_phone if char.isdigit())
                                if 7 <= len(digits) <= 15:
                                    phone = f"+{digits}"
                            two_fa_password = str(
                                sidecar_data.get("twoFA")
                                or sidecar_data.get("password")
                                or sidecar_data.get("2fa")
                                or ""
                            )
                    except Exception as exc:
                        sidecar_data = {}
                        self.log(f"⚠️ [{s_name}] JSON рядом с session не прочитан: {exc}")
                detected_geo = detect_country_by_phone(phone) if phone else "🌐 Другое"
                client_profile = client_profile_from_metadata(
                    sidecar_data, country_name=detected_geo
                )
                if client_profile is None:
                    client_profile = generate_client_profile(
                        country_name=detected_geo,
                        client_type=self.config_data.get(
                            "default_client_type", "telegram_android"
                        ),
                        api_pools=self.config_data.get("api_pools", []),
                        source="generated_missing_json",
                    )
                fp = fingerprint_from_client_profile(client_profile)
                api_profile = api_from_client_profile(client_profile)
                profile_errors, profile_warnings = assess_client_profile(client_profile)
                route_seed = {
                    "id": str(uuid.uuid4()),
                    "phone": phone,
                    "country": detected_geo,
                    "session": s_name,
                    "client_profile": client_profile,
                    "fingerprint": fp,
                    "api_profile": api_profile,
                    "proxy_discovery_pending": not bool(phone),
                }
                visible_profile = (
                    sidecar_data.get("telegram_profile", {})
                    if isinstance(sidecar_data, dict) else {}
                )
                if isinstance(visible_profile, dict):
                    imported_gender = normalize_profile_gender(visible_profile.get("gender"))
                    if imported_gender in {"male", "female"}:
                        route_seed["profile_gender"] = imported_gender
                        route_seed["profile_gender_source"] = "imported_json"
                    for source_key, target_key in (
                        ("target_name", "profile_target_name"),
                        ("target_bio", "profile_target_bio"),
                        ("target_username", "profile_target_username"),
                    ):
                        value = str(visible_profile.get(source_key, "") or "").strip()
                        if value:
                            route_seed[target_key] = value

                discovery_proxy_configured = bool(
                    not phone and self.config_data.get("proxy_discovery_proxy_id", "")
                )
                discovery_proxy_id = ""
                if discovery_proxy_configured:
                    try:
                        proxy_str, proxy_id = self.auth.discovery_proxy_route(acc=route_seed)
                        discovery_proxy_id = proxy_id
                    except (ValueError, RuntimeError) as exc:
                        proxy_str, proxy_id = "", ""
                        self.log(f"⚠️ [{s_name}] прокси первичной проверки недоступен: {exc}")
                elif self.config_data.get("proxy_auto_assign_by_geo", True):
                    proxy_str, _, proxy_id = self.auth._get_proxy_by_geo(
                        detected_geo, account=route_seed
                    )
                else:
                    proxy_str, proxy_id = "", ""

                entry = {
                    **route_seed,
                    "name": "", "phone": phone,
                    "country": detected_geo, "username": "", "session": s_name,
                    "proxy": proxy_str or "", "proxy_id": proxy_id or "",
                    "proxy_assignment_done": True,
                    "proxy_discovery_pending": not bool(phone),
                    "proxy_required": bool(proxy_str) or bool(
                        self.config_data.get("proxy_require_for_new_accounts", False)
                    ) or discovery_proxy_configured,
                    "connection_mode": (
                        "proxy" if proxy_str else
                        "blocked" if discovery_proxy_configured or self.config_data.get(
                            "proxy_require_for_new_accounts", False
                        ) else "direct"
                    ),
                    "status": "⚪ Не проверен",
                    "device_info": f"{fp['device_model']} ({fp['system_version']})",
                    "fingerprint": fp, "api_profile": api_profile,
                    "client_profile": client_profile,
                    "client_profile_status": (
                        "needs_review" if profile_errors
                        else "review" if profile_warnings
                        else "locked"
                    ),
                    "client_profile_error": "; ".join(profile_errors + profile_warnings),
                    "client_profile_signature": client_profile.get("signature", ""),
                    "client_profile_locked": True,
                    "is_packaged": False,
                    "lifecycle_stage": "review",
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "age_started_epoch": time.time(),
                    "twoFA": two_fa_password,
                    "twofa_status": "unknown",
                    "is_2fa_set": False,
                    "twofa_password_known": bool(two_fa_password),
                    "twofa_managed": False,
                    "twofa_managed_verified": False,
                    "profile_identity_verified": False
                }
                if discovery_proxy_id:
                    entry["discovery_proxy_id_used"] = discovery_proxy_id
                entry["session_storage_folder"] = s_file.relative_to(SESSIONS_DIR).parts[0]
                self.config_data.setdefault("accounts", []).append(entry)
                existing.add(s_name)
                updated = True
        if updated: self.persist_config()

    @staticmethod
    def lifecycle_label(stage):
        return {
            "added": "Добавлен",
            "incubation": "Отлежка",
            "waiting_profile": "Ожидание оформления",
            "profile_setup": "Оформление",
            "waiting_2fa": "Ожидание 2FA",
            "twofa_password_required": "Нужен пароль 2FA",
            "ready": "Готов",
            "paused": "Пауза",
            "review": "Проверка"
        }.get(stage, "Проверка")

    def account_age_anchor_epoch(self, acc):
        """Return the single persisted real-time age anchor for an account."""
        try:
            saved = float(acc.get("age_started_epoch", 0) or 0)
        except (TypeError, ValueError):
            saved = 0.0
        if saved > 0:
            return saved
        raw = acc.get("added_at") or acc.get("created_at")
        anchor = parse_anchor_epoch(raw)
        acc["age_started_epoch"] = anchor
        if not acc.get("added_at"):
            acc["added_at"] = datetime.fromtimestamp(anchor).strftime("%Y-%m-%d %H:%M:%S")
        return anchor

    def account_age_seconds(self, acc, now_epoch=None):
        return real_elapsed_seconds(self.account_age_anchor_epoch(acc), now_epoch=now_epoch)

    def account_age_days(self, acc, now_epoch=None):
        """Number of complete 24-hour periods elapsed since account addition."""
        return real_full_days(self.account_age_anchor_epoch(acc), now_epoch=now_epoch)

    def account_day_number(self, acc, now_epoch=None):
        """Day 1 = first 24h; Day 2 starts exactly 24h after the account was added."""
        return real_day_number(self.account_age_anchor_epoch(acc), now_epoch=now_epoch)

    def account_age_text(self, acc, now_epoch=None):
        return format_real_elapsed(self.account_age_anchor_epoch(acc), now_epoch=now_epoch)

    def lifecycle_plan(self, acc):
        # Lifecycle timing is intentionally centralized in Settings. Older
        # per-account overrides are migrated away so the dashboard and the
        # scheduler always use the same global rules.
        def non_negative(global_name, default):
            value = self.config_data.get(global_name, default)
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                return max(0, int(default))

        profile_days = non_negative("ap_profile_days", 3)
        return {
            "custom": False,
            # «Отлежка» больше не имеет отдельного таймера: это просто период
            # реального возраста до срока автоматического оформления.
            "incubation_enabled": bool(self.config_data.get("safe_mode_auto_profile", True)) and profile_days > 0,
            "incubation_days": profile_days,
            "profile_enabled": bool(self.config_data.get("safe_mode_auto_profile", True)),
            "profile_days": profile_days,
            "twofa_enabled": bool(self.config_data.get("safe_mode_auto_2fa", True)),
            "twofa_days": non_negative("ap_auto_2fa_days", 5),
        }

    def adaptation_plan(self):
        def positive_int(name, default, minimum=1):
            try:
                return max(minimum, int(self.config_data.get(name, default) or default))
            except (TypeError, ValueError):
                return max(minimum, int(default))

        def nonnegative_float(name, default):
            try:
                return max(0.0, float(self.config_data.get(name, default)))
            except (TypeError, ValueError):
                return max(0.0, float(default))

        return {
            "enabled": bool(self.config_data.get("safe_adaptation_enabled", True)),
            "days": positive_int("safe_adaptation_days", 3),
            "checkpoints": positive_int("safe_adaptation_checkpoints", 3),
            "interval_hours": nonnegative_float("safe_adaptation_interval_hours", 24),
        }

    def adaptation_progress_text(self, acc):
        plan = self.adaptation_plan()
        if not plan["enabled"]:
            return "Адаптация выключена"
        status = str(acc.get("adaptation_status", "not_started") or "not_started")
        checkpoints = max(0, int(acc.get("adaptation_checkpoints", 0) or 0))
        if status == "complete":
            return "Адаптация завершена"
        if status == "paused":
            return f"Адаптация на паузе · {checkpoints}/{plan['checkpoints']}"
        if status == "active":
            return f"Адаптация · {checkpoints}/{plan['checkpoints']} проверок"
        return "Адаптация ещё не началась"

    @staticmethod
    def _text_timestamp_epoch(value):
        text = str(value or "").strip()
        if not text:
            return 0.0
        try:
            return datetime.fromisoformat(text).timestamp()
        except (TypeError, ValueError):
            return 0.0

    def _advance_safe_adaptation(self, acc):
        """Advance metadata-only adaptation after a successful diagnostic check."""
        plan = self.adaptation_plan()
        if not plan["enabled"]:
            acc["adaptation_status"] = "disabled"
            return False

        restricted = (
            acc.get("spam_bot_status") in {"limited", "temporary", "permanent"}
            or acc.get("restriction_state") not in {"", "none"}
            or acc.get("outbound_paused")
            or acc.get("telegram_restricted")
        )
        if restricted:
            changed = acc.get("adaptation_status") != "paused"
            acc["adaptation_status"] = "paused"
            if changed:
                self.audit_event(
                    "safe_adaptation_paused", acc,
                    {"reason": acc.get("restriction_state") or acc.get("spam_bot_status")},
                )
            return changed

        if acc.get("spam_bot_status") != "clear":
            return False
        if acc.get("proxy_required") and acc.get("proxy_route_status") not in {"verified", "ok"}:
            return False

        now = time.time()
        changed = False
        started_epoch = self._text_timestamp_epoch(acc.get("adaptation_started_at"))
        if not started_epoch:
            acc["adaptation_started_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            started_epoch = now
            acc["adaptation_status"] = "active"
            self.audit_event("safe_adaptation_started", acc, {})
            changed = True

        next_epoch = float(acc.get("adaptation_next_check_epoch", 0) or 0)
        if now >= next_epoch and acc.get("adaptation_status") != "complete":
            acc["adaptation_checkpoints"] = max(
                0, int(acc.get("adaptation_checkpoints", 0) or 0)
            ) + 1
            acc["adaptation_last_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            acc["adaptation_next_check_epoch"] = now + plan["interval_hours"] * 3600
            acc["adaptation_status"] = "active"
            self.audit_event(
                "safe_adaptation_checkpoint", acc,
                {"checkpoint": acc["adaptation_checkpoints"]},
            )
            changed = True

        elapsed_days = max(0.0, (now - started_epoch) / 86400)
        if (
            elapsed_days >= plan["days"]
            and int(acc.get("adaptation_checkpoints", 0) or 0) >= plan["checkpoints"]
        ):
            if acc.get("adaptation_status") != "complete":
                acc["adaptation_status"] = "complete"
                acc["adaptation_completed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self.audit_event("safe_adaptation_completed", acc, {})
                changed = True
        return changed

    def account_added_datetime(self, acc):
        try:
            return datetime.fromtimestamp(self.account_age_anchor_epoch(acc))
        except (OSError, OverflowError, ValueError):
            return None

    def days_until_account_age(self, acc, target_days):
        remaining = remaining_to_full_days(
            self.account_age_anchor_epoch(acc), max(0, int(target_days))
        )
        return max(0, int(math.ceil(remaining / 86400)))

    def time_until_account_age_text(self, acc, target_days):
        remaining = remaining_to_full_days(
            self.account_age_anchor_epoch(acc), max(0, int(target_days))
        )
        return format_real_remaining(remaining)

    def lifecycle_progress_text(self, acc):
        stage = acc.get("lifecycle_stage") or self.derive_lifecycle_stage(acc)
        plan = self.lifecycle_plan(acc)
        if stage in {"incubation", "waiting_profile"}:
            return f"Оформление через {self.time_until_account_age_text(acc, plan['profile_days'])}"
        if stage == "profile_setup":
            return "Оформление доступно"
        if stage == "waiting_2fa":
            remaining_seconds = remaining_to_full_days(
                self.account_age_anchor_epoch(acc), plan["twofa_days"]
            )
            return "2FA доступна" if remaining_seconds <= 0 else f"2FA через {format_real_remaining(remaining_seconds)}"
        if stage == "twofa_password_required":
            return "Нужен текущий пароль 2FA"
        if stage == "ready":
            if (
                self.adaptation_plan()["enabled"]
                and acc.get("adaptation_status") != "complete"
            ):
                return self.adaptation_progress_text(acc)
            return "Все этапы завершены"
        if stage == "paused":
            reason = str(acc.get("outbound_pause_reason", "") or "ручная проверка")
            return f"Пауза: {reason}"
        if stage == "review":
            return "Сначала проверка Session"
        return "Ожидает обработки"

    def derive_lifecycle_stage(self, acc, avatar_reservations=None):
        status = acc.get("status", "")
        if str(acc.get("folder", "active")) != "active" or str(acc.get("operator_state", "active")) != "active":
            return "paused"
        if acc.get("outbound_paused"):
            return "paused"
        if status.startswith(("🔴", "🟠", "🟡", "⚪")):
            return "review"
        plan = self.lifecycle_plan(acc)
        if plan["profile_enabled"]:
            avatar_was_skipped = (
                isinstance(acc.get("profile_components"), dict)
                and acc["profile_components"].get("avatar") == "skipped_no_files"
            )
            avatar_sets, _avatar_source = avatar_sets_for_profile(
                acc.get("country", "🌐 Другое"),
                acc.get("profile_gender", "unknown"),
            )
            avatar_files_available = False
            # Scanning every account for avatar reservations is O(all accounts);
            # skip it when the pool has no images at all, which is the common
            # case for a GEO without uploaded avatars.
            if avatar_sets:
                avatar_country = str(acc.get("country", "") or "🌐 Другое")
                avatar_gender = normalize_profile_gender(acc.get("profile_gender"))
                if avatar_reservations is None:
                    allocated_avatar_files = self.auth._allocated_avatar_files(
                        acc, avatar_country, avatar_gender
                    )
                else:
                    allocated_avatar_files = self.auth.allocated_from_pool(
                        avatar_reservations, acc, avatar_country, avatar_gender
                    )
                for avatar_set in avatar_sets:
                    for avatar_path in avatar_set:
                        try:
                            relative_name = avatar_path.resolve().relative_to(
                                AVATARS_DIR.resolve()
                            ).as_posix().casefold()
                        except (ValueError, OSError):
                            continue
                        if relative_name not in allocated_avatar_files:
                            avatar_files_available = True
                            break
                    if avatar_files_available:
                        break
            profile_required = (
                not acc.get("is_packaged") or (avatar_was_skipped and avatar_files_available)
            )
            profile_days = plan["profile_days"]
            if profile_required and self.account_age_days(acc) < profile_days:
                return "incubation"
            if profile_required:
                return "profile_setup"
        if not plan["twofa_enabled"]:
            return "ready"
        if acc.get("twofa_managed"):
            return "ready"
        twofa_days = plan["twofa_days"]
        if (
            self.account_age_days(acc) >= twofa_days
            and acc.get("twofa_status") == "enabled"
            and not acc.get("twofa_password_known")
        ):
            return "twofa_password_required"
        return "waiting_2fa"

    def update_account_lifecycle(self, acc, save=False, avatar_reservations=None):
        old_stage = acc.get("lifecycle_stage", "added")
        new_stage = self.derive_lifecycle_stage(acc, avatar_reservations)
        if old_stage == new_stage:
            return False
        acc["lifecycle_stage"] = new_stage
        acc["lifecycle_changed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.audit_event("lifecycle_changed", acc, {"from": old_stage, "to": new_stage})
        if save:
            self.save_account_entry(acc)
        return True

    @staticmethod
    def account_export_label(acc):
        exported_at = str(acc.get("exported_at", "") or "")
        if acc.get("exported") and exported_at:
            format_label = {
                "session": "Session",
                "tdata": "TData",
                "both": "Оба",
            }.get(str(acc.get("exported_format", "") or ""), "Готов")
            date_label = exported_at.split(" ", 1)[0]
            return f"✓ {format_label} · {date_label}"
        if acc.get("last_export_attempt_status") == "partial":
            return "⚠ Частично"
        return "—"

    @staticmethod
    def _account_status_filter_options():
        return [
            "Валидные",
            "Невалидные",
            "На паузе",
            "FloodWait",
            "Session Guard риск",
            "С ограничениями",
            "Требуют внимания",
            "Адаптация",
            "Ready / готовые",
            "С ошибкой",
        ]

    @staticmethod
    def _action_filter_options():
        return [
            "Не оформлен профиль",
            "Проблема с прокси",
            "Нет подтверждённых групп",
            "Давно не проверялся",
            "Ошибки Автопилота",
        ]

    @staticmethod
    def _profile_filter_options():
        return [
            "Есть аватар", "Нет аватара",
            "Есть username", "Нет username",
        ]

    @staticmethod
    def _twofa_filter_options():
        return ["Есть 2FA", "Нет 2FA", "Статус 2FA неизвестен"]

    @staticmethod
    def _render_filter_button_text(title, options, selected, all_text):
        options = [str(item) for item in options]
        selected_ordered = [item for item in options if item in set(selected or ())]
        if not selected_ordered or len(selected_ordered) >= len(options):
            return f"{title}: {all_text}"
        if len(selected_ordered) == 1:
            text = selected_ordered[0]
            if len(text) > 17:
                text = text[:16] + "…"
            return f"{title}: {text}"
        return f"{title}: {len(selected_ordered)} выбр."

    def _update_account_filter_button_labels(self, known_countries=None):
        status_options = self._account_status_filter_options()
        self._status_filter_selected = {
            item for item in self._status_filter_selected if item in set(status_options)
        }
        if hasattr(self, "status_filter_button") and self.status_filter_button.winfo_exists():
            self.status_filter_button.configure(
                text=self._render_filter_button_text(
                    "Статус", status_options, self._status_filter_selected, "все"
                )
            )

        known_countries = list(
            known_countries
            if known_countries is not None
            else self.countries_for_accounts(self.config_data.get("accounts", []))
        )
        country_options = set(known_countries)
        self._country_filter_selected = {
            item for item in self._country_filter_selected if item in country_options
        }
        if hasattr(self, "country_filter_button") and self.country_filter_button.winfo_exists():
            self.country_filter_button.configure(
                text=self._render_filter_button_text(
                    "Страны", known_countries, self._country_filter_selected, "все"
                )
            )

        action_options = self._action_filter_options()
        self._action_filter_selected = {
            item for item in self._action_filter_selected if item in set(action_options)
        }
        if hasattr(self, "action_filter_button") and self.action_filter_button.winfo_exists():
            self.action_filter_button.configure(
                text=(
                    f"Требуют действий: {len(self._action_filter_selected)} выбр."
                    if len(self._action_filter_selected) == len(action_options)
                    else self._render_filter_button_text(
                        "Требуют действий", action_options, self._action_filter_selected, "все"
                    )
                )
            )

        profile_options = self._profile_filter_options()
        self._profile_filter_selected = {
            item for item in self._profile_filter_selected if item in set(profile_options)
        }
        if hasattr(self, "profile_filter_button") and self.profile_filter_button.winfo_exists():
            self.profile_filter_button.configure(
                text=self._render_filter_button_text(
                    "Доп.", profile_options, self._profile_filter_selected, "все"
                )
            )

        twofa_options = self._twofa_filter_options()
        self._twofa_filter_selected = {
            item for item in self._twofa_filter_selected if item in set(twofa_options)
        }
        if hasattr(self, "twofa_filter_button") and self.twofa_filter_button.winfo_exists():
            self.twofa_filter_button.configure(
                text=self._render_filter_button_text(
                    "2FA", twofa_options, self._twofa_filter_selected, "любая"
                )
            )

    def _close_account_filter_popup(self):
        popup = getattr(self, "_account_filter_popup", None)
        self._account_filter_popup = None
        self._account_filter_popup_anchor = None
        if popup is not None:
            try:
                if popup.winfo_exists():
                    popup.destroy()
            except tk.TclError:
                pass

    def _open_account_multiselect_dropdown(self, *, options, selected, on_change, anchor_widget):
        """Combobox-like dropdown with multi-select; no separate titled dialog."""
        options = [str(item) for item in options if str(item).strip()]
        if not options or anchor_widget is None or not anchor_widget.winfo_exists():
            return

        existing = getattr(self, "_account_filter_popup", None)
        existing_anchor = getattr(self, "_account_filter_popup_anchor", None)
        if existing is not None:
            try:
                exists = existing.winfo_exists()
            except tk.TclError:
                exists = False
            self._close_account_filter_popup()
            if exists and existing_anchor is anchor_widget:
                return

        colors = THEMES.get(
            self.current_theme_name, THEMES["🌙 Тёмная (Dark Slate)"]
        )
        popup = tk.Toplevel(self)
        # Important on Windows: an overrideredirect Toplevel maps at 0,0 if we let
        # Tk calculate its requested size before assigning final geometry. Keep it
        # hidden until the anchor coordinates and popup size are both known.
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(self)
        popup.configure(background=colors["border"])
        self._account_filter_popup = popup
        self._account_filter_popup_anchor = anchor_widget

        outer = tk.Frame(
            popup,
            background=colors["border"],
            borderwidth=0,
            highlightthickness=0,
        )
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        selected_set = set(selected or ())

        def rendered_options():
            return tuple(
                f"{'☑' if option in selected_set else '☐'}  {option}"
                for option in options
            )

        listbox_items = tk.StringVar(value=rendered_options())
        listbox = tk.Listbox(
            outer,
            listvariable=listbox_items,
            selectmode="browse",
            exportselection=False,
            activestyle="none",
            background=colors["entry_bg"],
            foreground=colors["entry_fg"],
            selectbackground=colors["tree_sel"],
            selectforeground=colors["entry_fg"],
            borderwidth=0,
            highlightthickness=0,
            relief="flat",
            cursor="hand2",
            font=("Segoe UI", self.ui_font_size),
            height=min(12, max(3, len(options))),
            width=max(20, min(36, max(len(option) for option in options) + 5)),
        )
        listbox.pack(side="left", fill="both", expand=True)

        if len(options) > 12:
            scrollbar = ttk.Scrollbar(outer, orient="vertical", command=listbox.yview)
            scrollbar.pack(side="right", fill="y")
            listbox.configure(yscrollcommand=scrollbar.set)

        def toggle_index(index):
            if index is None or index < 0 or index >= len(options):
                return
            option = options[index]
            if option in selected_set:
                selected_set.remove(option)
            else:
                selected_set.add(option)
            listbox_items.set(rendered_options())
            try:
                listbox.selection_clear(0, "end")
                listbox.selection_set(index)
                listbox.activate(index)
                listbox.see(index)
            except tk.TclError:
                pass
            on_change(set(selected_set))

        def toggle_from_mouse(event):
            index = listbox.nearest(event.y)
            # Ignore a click below the final visible row.
            try:
                bbox = listbox.bbox(index)
            except tk.TclError:
                bbox = None
            if bbox is None:
                return "break"
            _x, y, _w, height = bbox
            if event.y < y or event.y > y + height:
                return "break"
            toggle_index(index)
            return "break"

        def toggle_active(_event=None):
            try:
                index = int(listbox.index("active"))
            except (tk.TclError, ValueError):
                return "break"
            toggle_index(index)
            return "break"

        listbox.bind("<Button-1>", toggle_from_mouse)
        listbox.bind("<space>", toggle_active)
        listbox.bind("<Return>", toggle_active)
        listbox.bind("<Escape>", lambda _e: self._close_account_filter_popup())

        def close_if_focus_left():
            try:
                if not popup.winfo_exists():
                    return
                focused = popup.focus_get()
                if focused is None or not str(focused).startswith(str(popup)):
                    self._close_account_filter_popup()
            except tk.TclError:
                self._close_account_filter_popup()

        popup.bind("<FocusOut>", lambda _e: popup.after(80, close_if_focus_left), add="+")

        # Refresh the main layout first: this is what makes winfo_rootx/y reliable
        # after resize/maximize/DPI changes. The popup itself is still withdrawn,
        # so there is no flash in the upper-left corner.
        try:
            self.update_idletasks()
            anchor_widget.update_idletasks()
        except tk.TclError:
            self._close_account_filter_popup()
            return

        popup.update_idletasks()
        anchor_x = int(anchor_widget.winfo_rootx())
        anchor_y = int(anchor_widget.winfo_rooty())
        anchor_w = max(1, int(anchor_widget.winfo_width()))
        anchor_h = max(1, int(anchor_widget.winfo_height()))
        desired_width = max(anchor_w, int(popup.winfo_reqwidth()))
        desired_height = max(1, int(popup.winfo_reqheight()))

        # Normal combobox behaviour: open directly below the clicked filter.
        x = anchor_x
        y = anchor_y + anchor_h

        # Keep the list on-screen. winfo_vroot* also behaves better than hard 0,0
        # assumptions on Windows virtual desktops / multiple monitors.
        try:
            vroot_x = int(popup.winfo_vrootx())
            vroot_y = int(popup.winfo_vrooty())
            vroot_w = int(popup.winfo_vrootwidth())
            vroot_h = int(popup.winfo_vrootheight())
        except tk.TclError:
            vroot_x = 0
            vroot_y = 0
            vroot_w = int(popup.winfo_screenwidth())
            vroot_h = int(popup.winfo_screenheight())

        if vroot_w > 0 and x + desired_width > vroot_x + vroot_w:
            x = max(vroot_x, vroot_x + vroot_w - desired_width - 4)
        if vroot_h > 0 and y + desired_height > vroot_y + vroot_h:
            above_y = anchor_y - desired_height
            y = above_y if above_y >= vroot_y else max(vroot_y, y)

        popup.geometry(f"{desired_width}x{desired_height}+{x}+{y}")
        popup.deiconify()
        popup.lift()
        try:
            popup.focus_force()
            listbox.focus_set()
        except tk.TclError:
            pass

    def _open_status_filter_dialog(self):
        self._open_account_multiselect_dropdown(
            options=self._account_status_filter_options(),
            selected=self._status_filter_selected,
            on_change=self._apply_status_filter_selection,
            anchor_widget=getattr(self, "status_filter_button", None),
        )

    def _apply_status_filter_selection(self, selected):
        self._status_filter_selected = set(selected or ())
        self._update_account_filter_button_labels()
        self._schedule_account_filter_refresh()

    def _open_country_filter_dialog(self):
        self._open_account_multiselect_dropdown(
            options=self.countries_for_accounts(self.config_data.get("accounts", [])),
            selected=self._country_filter_selected,
            on_change=self._apply_country_filter_selection,
            anchor_widget=getattr(self, "country_filter_button", None),
        )

    def _apply_country_filter_selection(self, selected):
        self._country_filter_selected = set(selected or ())
        self._update_account_filter_button_labels()
        self._schedule_account_filter_refresh()

    def _open_action_filter_dialog(self):
        self._open_account_multiselect_dropdown(
            options=self._action_filter_options(),
            selected=self._action_filter_selected,
            on_change=self._apply_action_filter_selection,
            anchor_widget=getattr(self, "action_filter_button", None),
        )

    def _apply_action_filter_selection(self, selected):
        self._action_filter_selected = set(selected or ())
        self._update_account_filter_button_labels()
        self._schedule_account_filter_refresh()

    def _open_profile_filter_dialog(self):
        self._open_account_multiselect_dropdown(
            options=self._profile_filter_options(),
            selected=self._profile_filter_selected,
            on_change=self._apply_profile_filter_selection,
            anchor_widget=getattr(self, "profile_filter_button", None),
        )

    def _apply_profile_filter_selection(self, selected):
        self._profile_filter_selected = set(selected or ())
        self._update_account_filter_button_labels()
        self._schedule_account_filter_refresh()

    def _open_twofa_filter_dialog(self):
        self._open_account_multiselect_dropdown(
            options=self._twofa_filter_options(),
            selected=self._twofa_filter_selected,
            on_change=self._apply_twofa_filter_selection,
            anchor_widget=getattr(self, "twofa_filter_button", None),
        )

    def _apply_twofa_filter_selection(self, selected):
        self._twofa_filter_selected = set(selected or ())
        self._update_account_filter_button_labels()
        self._schedule_account_filter_refresh()

    def _clear_account_extra_filters(self):
        self._status_filter_selected.clear()
        self._country_filter_selected.clear()
        self._profile_filter_selected.clear()
        self._action_filter_selected.clear()
        self._twofa_filter_selected.clear()
        self._close_account_filter_popup()
        self._update_account_filter_button_labels()
        self._reset_account_page()

    @staticmethod
    def _action_filter_tags(account, *, profile_enabled=True, group_targets_enabled=False,
                            member_account_ids=(), proxy_by_id=None, failed_account_ids=(),
                            health_interval_hours=12.0, now=None):
        """Action categories from existing state, without Telegram requests or mutations.

        Lack of *confirmed* membership is not proof that a Telegram account is
        physically outside a group; it just has no verified membership in our queue.
        """
        tags = set()
        stage = str(account.get("lifecycle_stage") or "")
        # This is a table filter, not an Autopilot capability check.  Turning
        # automatic profile setup off must not hide accounts whose profile is
        # still incomplete.
        if not account.get("is_packaged") or stage in {
            "profile_setup", "incubation", "waiting_profile"
        }:
            tags.add("Не оформлен профиль")

        proxy_id = str(account.get("proxy_id") or "")
        proxy = (proxy_by_id or {}).get(proxy_id) if proxy_id else None
        route = str(account.get("proxy_route_status") or "").casefold()
        proxy_status = str((proxy or {}).get("status") or "").casefold()
        proxy_last_error = str((proxy or {}).get("last_error") or "").strip()
        proxy_bad_status = any(
            token in proxy_status
            for token in (
                "ошиб", "недоступ", "не работает", "geo не совп",
                "failed", "error", "dead", "offline", "unavailable",
            )
        )
        proxy_problem = (
            (bool(account.get("proxy_required")) and not proxy_id)
            or (bool(proxy_id) and proxy is None)
            or route in {
                "blocked", "verification_unavailable", "unverified",
                "failed", "error", "proxy_failed",
            }
            or bool(proxy_last_error)
            or bool((proxy or {}).get("geo_mismatch", False))
            or ((proxy or {}).get("assignment_eligible") is False)
            or proxy_bad_status
        )
        if proxy_problem:
            tags.add("Проблема с прокси")

        account_id = str(account.get("id") or account.get("telegram_user_id")
                         or account.get("session") or account.get("phone") or "").strip()
        if group_targets_enabled and account_id and account_id not in member_account_ids:
            tags.add("Нет подтверждённых групп")

        # Unknown/missing timestamp means that no successful check is recorded.
        stamp = str(account.get("last_health_check_at") or "").strip()
        try:
            checked = datetime.fromisoformat(stamp)
        except (ValueError, TypeError):
            checked = None
        current = now or datetime.now(checked.tzinfo if checked else None)
        if checked is not None and checked.tzinfo is not None and current.tzinfo is None:
            current = current.replace(tzinfo=checked.tzinfo)
        if checked is None or checked + timedelta(hours=max(0.01, health_interval_hours)) < current:
            tags.add("Давно не проверялся")

        if account_id and account_id in failed_account_ids:
            tags.add("Ошибки Автопилота")
        return tags

    def _action_filter_context(self):
        """Compute shared indexes once, not once per account/table row."""
        try:
            interval = max(0.01, float(self.config_data.get("health_check_interval_hours", 12) or 12))
        except (TypeError, ValueError):
            interval = 12.0
        proxy_index = {
            str(proxy.get("id")): proxy
            for proxy in self.config_data.get("proxies", [])
            if isinstance(proxy, dict) and proxy.get("id")
        }
        enabled_groups = bool(self.config_data.get("group_join_enabled", False)) and bool(
            self.config_data.get("group_join_targets", [])
        )
        members = set()
        if enabled_groups:
            for account in self.config_data.get("accounts", []):
                account_id = scheduler_account_id(account)
                if account_id and self.group_join_queue.membership_targets_for_account(account_id):
                    members.add(account_id)

        failed = set()
        cutoff = datetime.now() - timedelta(hours=24)
        with self.autopilot_scheduler._lock:
            for task in self.autopilot_scheduler.state.tasks:
                if task.kind == "health_check" or not task.account_id:
                    continue
                error = str(task.error or "").casefold()
                if not error or error in {"not_due", "cancelled", "recovered after application restart"}:
                    continue
                try:
                    updated = datetime.fromisoformat(str(task.updated_at or ""))
                    if updated.tzinfo is not None:
                        updated = updated.astimezone().replace(tzinfo=None)
                    recent = updated >= cutoff
                except (ValueError, TypeError, OSError):
                    recent = False
                if not recent:
                    continue
                if task.status in {"scheduled", "running"} and task.attempts:
                    failed.add(str(task.account_id))
                elif task.status == "failed":
                    failed.add(str(task.account_id))
        return {
            "profile_enabled": bool(self.config_data.get("safe_mode_auto_profile", True)),
            "group_targets_enabled": enabled_groups,
            "member_account_ids": members,
            "proxy_by_id": proxy_index,
            "failed_account_ids": failed,
            "health_interval_hours": interval,
            "now": datetime.now(),
        }

    @staticmethod
    def _account_twofa_filter_label(account):
        status = str(account.get("twofa_status", "unknown") or "unknown").strip().lower()
        if status == "enabled" or bool(account.get("is_2fa_set")):
            return "Есть 2FA"
        if status == "disabled":
            return "Нет 2FA"
        return "Статус 2FA неизвестен"

    def _account_status_filter_tags(self, account):
        tags = set()
        status = str(account.get("status", "") or "")
        stage = str(account.get("lifecycle_stage") or self.derive_lifecycle_stage(account) or "")
        operator_state = str(account.get("operator_state", "active") or "active")
        folder = str(account.get("folder", "active") or "active")
        restriction_state = str(account.get("restriction_state", "") or "")
        spam_state = str(account.get("spam_bot_status", "") or "")
        health_level = str(account.get("health_level", "") or "")
        last_error_category = str(account.get("last_error_category", "") or "").casefold()
        last_error = str(account.get("last_error", "") or "").strip()
        pause_reason = str(account.get("outbound_pause_reason", "") or "").casefold()

        is_valid = "Валид" in status or status.startswith("🟢")
        if is_valid:
            tags.add("Валидные")

        explicitly_invalid = (
            status.startswith(("🔴", "🟠"))
            or restriction_state == "authorization_required"
            or operator_state in {"banned", "permanent_restricted"}
        )
        if explicitly_invalid:
            tags.add("Невалидные")

        if stage == "paused" or bool(account.get("outbound_paused")) or operator_state != "active" or folder != "active":
            tags.add("На паузе")

        if last_error_category == "floodwait" or "floodwait" in status.casefold() or "floodwait" in pause_reason:
            tags.add("FloodWait")

        if str(account.get("session_guard_status", "") or "") == "risk":
            tags.add("Session Guard риск")

        if spam_state in {"limited", "temporary", "permanent"} or restriction_state not in {"", "none"} or bool(account.get("telegram_restricted")):
            tags.add("С ограничениями")

        profile_needs_attention = account.get("client_profile_status") in {"review", "legacy_review", "needs_review", "unassigned"}
        if health_level not in {"", "healthy"} or profile_needs_attention:
            tags.add("Требуют внимания")

        adaptation_status = str(account.get("adaptation_status", "") or "")
        adaptation_enabled = bool(self.config_data.get("safe_adaptation_enabled", True))
        if adaptation_status in {"active", "paused"} or (adaptation_enabled and stage == "ready" and adaptation_status not in {"complete", "disabled"}):
            tags.add("Адаптация")

        if stage == "ready":
            tags.add("Ready / готовые")

        error_category_present = last_error_category not in {"", "none", "ok", "clear", "unknown"}
        if last_error or error_category_present or str(account.get("session_guard_status", "") or "") == "error" or "ошиб" in status.casefold() or status.startswith("🟠"):
            tags.add("С ошибкой")

        return tags

    @staticmethod
    def countries_for_accounts(accounts):
        """Return only GEO values that are actually present in account records."""
        present = {
            str(account.get("country", "") or "🌐 Другое").strip()
            for account in accounts
            if str(account.get("country", "") or "").strip()
        }
        ordered = [country for country in country_catalog_labels() if country in present]
        for country in sorted(present, key=str.casefold):
            if country not in ordered:
                ordered.append(country)
        return ordered

    def _render_account_rows_chunked(
        self, rows, generation, selected_ids, yview_start, start_index=0
    ):
        """Update the large Treeview in short chunks so Tk keeps repainting."""
        if generation != self._account_render_generation or self._closing:
            return

        tree = self.accounts_tree
        chunk_size = 45
        end_index = min(len(rows), start_index + chunk_size)

        try:
            for index in range(start_index, end_index):
                iid, values, tags = rows[index]
                if tree.exists(iid):
                    current_values = tuple(tree.item(iid, "values"))
                    current_tags = tuple(tree.item(iid, "tags"))
                    values_as_text = tuple(str(value) for value in values)
                    if current_values != values_as_text or current_tags != tuple(tags):
                        tree.item(iid, values=values, tags=tags)
                    if tree.index(iid) != index:
                        tree.move(iid, "", index)
                else:
                    tree.insert("", "end", iid=iid, values=values, tags=tags)

            if end_index < len(rows):
                self._account_render_after_id = self.after(
                    1,
                    lambda: self._render_account_rows_chunked(
                        rows,
                        generation,
                        selected_ids,
                        yview_start,
                        end_index,
                    ),
                )
                return

            desired_ids = {iid for iid, _values, _tags in rows}
            stale_ids = [
                iid for iid in tree.get_children()
                if iid not in desired_ids
            ]
            if stale_ids:
                tree.delete(*stale_ids)

            keep_selected = [
                iid for iid in selected_ids
                if iid in desired_ids and tree.exists(iid)
            ]
            if keep_selected:
                tree.selection_set(keep_selected)

            try:
                tree.yview_moveto(yview_start)
            except tk.TclError:
                pass

            self._account_render_after_id = None
            self._show_selected_account_summary()
        except tk.TclError:
            self._account_render_after_id = None

    def refresh_accounts(self, sync_disk=True):
        if sync_disk:
            self.sync_sessions_from_disk()

        status_filter = set(self._status_filter_selected)
        known_countries = self.countries_for_accounts(
            self.config_data.get("accounts", [])
        )
        self._update_account_filter_button_labels(known_countries)
        country_filter = set(self._country_filter_selected)
        profile_filter = set(self._profile_filter_selected)
        action_filter = set(self._action_filter_selected)
        action_context = self._action_filter_context() if action_filter else None
        twofa_filter = set(self._twofa_filter_selected)
        query = self.search_var.get().strip().casefold()

        lifecycle_changed = False
        client_profiles_changed = False
        health_changed = False
        filtered_accounts = []

        # One reservation index per refresh instead of one O(n) scan per row.
        accounts = self.config_data.get("accounts", [])
        avatar_reservations = self.auth.avatar_reservations(accounts)

        for acc in accounts:
            normalize_account_metadata(acc)
            _client_profile, profile_changed = self.auth._ensure_client_profile(acc)
            client_profiles_changed = client_profiles_changed or profile_changed
            lifecycle_changed = (
                self.update_account_lifecycle(
                    acc, avatar_reservations=avatar_reservations
                )
                or lifecycle_changed
            )

            health_result = calculate_account_health(acc)
            before_health = (
                acc.get("health_score"),
                acc.get("health_level"),
                tuple(acc.get("health_reasons", [])),
            )
            acc.update(health_result)
            if before_health != (
                acc.get("health_score"),
                acc.get("health_level"),
                tuple(acc.get("health_reasons", [])),
            ):
                acc["health_updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                health_changed = True

            st = acc.get("status", "⚪ Не проверен")
            if status_filter and not (
                self._account_status_filter_tags(acc) & status_filter
            ):
                continue
            if country_filter and acc.get("country") not in country_filter:
                continue
            # Categories within this dropdown are OR; other filter groups are AND.
            if action_filter and not (
                self._action_filter_tags(acc, **action_context) & action_filter
            ):
                continue

            has_avatar = acc.get("profile_has_avatar")
            has_username = bool(str(acc.get("username", "") or "").strip())

            avatar_modes = {
                item for item in profile_filter
                if item in {"Есть аватар", "Нет аватара"}
            }
            if avatar_modes == {"Есть аватар"} and has_avatar is not True:
                continue
            if avatar_modes == {"Нет аватара"} and has_avatar is not False:
                continue

            username_modes = {
                item for item in profile_filter
                if item in {"Есть username", "Нет username"}
            }
            if username_modes == {"Есть username"} and not has_username:
                continue
            if username_modes == {"Нет username"} and has_username:
                continue

            if twofa_filter and (
                self._account_twofa_filter_label(acc) not in twofa_filter
            ):
                continue

            if query:
                searchable = " ".join(
                    str(value) for value in (
                        acc.get("phone", ""),
                        acc.get("name", ""),
                        acc.get("username", ""),
                        acc.get("telegram_name", ""),
                        acc.get("telegram_user_id", ""),
                        acc.get("country", ""),
                        acc.get("session", ""),
                        self.account_export_label(acc),
                        ACCOUNT_FOLDERS.get(
                            acc.get("folder"), acc.get("folder", "")
                        ),
                        ACCOUNT_STATES.get(
                            acc.get("operator_state"),
                            acc.get("operator_state", ""),
                        ),
                        acc.get("device_info", ""),
                        PROFILE_GENDER_LABELS.get(
                            normalize_profile_gender(
                                acc.get("profile_gender")
                            ),
                            "",
                        ),
                        (acc.get("client_profile") or {}).get("name", "")
                        if isinstance(acc.get("client_profile"), dict)
                        else "",
                        " ".join(map(str, acc.get("tags", []))),
                    )
                ).casefold()
                if query not in searchable:
                    continue

            filtered_accounts.append(acc)

        def sort_value(account):
            column = self._sort_column
            if column == "age":
                return self.account_age_days(account)
            if column == "folder":
                return ACCOUNT_FOLDERS.get(account.get("folder"), "")
            if column == "state":
                return ACCOUNT_STATES.get(account.get("operator_state"), "")
            if column == "stage":
                return self.lifecycle_label(account.get("lifecycle_stage"))
            if column == "next_step":
                return self.lifecycle_progress_text(account)
            if column == "health":
                return int(account.get("health_score", 0) or 0)
            if column == "export":
                return float(account.get("exported_epoch", 0) or 0)
            if column == "proxy":
                proxy = self.auth.proxy_by_id(account.get("proxy_id"))
                return str(
                    (proxy or {}).get("name")
                    or (proxy or {}).get("host")
                    or ""
                )
            return str(
                account.get(column, account.get("phone", ""))
            ).casefold()

        filtered_accounts.sort(
            key=sort_value,
            reverse=self._sort_reverse,
        )

        try:
            page_size = max(1, int(self.page_size_var.get()))
        except (TypeError, ValueError):
            page_size = 100

        total = len(filtered_accounts)
        page_count = max(1, math.ceil(total / page_size))
        self._account_page = min(
            max(0, self._account_page),
            page_count - 1,
        )
        start = self._account_page * page_size
        visible_accounts = filtered_accounts[start:start + page_size]

        self.account_page_var.set(
            f"Страница {self._account_page + 1} из {page_count}"
        )
        self.account_result_var.set(f"Найдено: {total}")

        rows = []
        for row_index, acc in enumerate(visible_accounts):
            st = acc.get("status", "⚪ Не проверен")
            raw_p = acc.get("proxy", "")
            assigned_proxy = self.auth.proxy_by_id(acc.get("proxy_id"))

            if assigned_proxy:
                proxy_name = (
                    assigned_proxy.get("name")
                    or assigned_proxy.get("host")
                    or "Proxy"
                )
                p_display = (
                    f"{proxy_name} · "
                    f"{assigned_proxy.get('status', '—')}"
                )
            else:
                p_display = (
                    raw_p.split("@")[-1]
                    if "@" in raw_p
                    else (raw_p or "Прямое")
                )

            st_text = st
            for prefix in ("🟢 ", "🟡 ", "🟠 ", "🔴 ", "⚪ "):
                if st_text.startswith(prefix):
                    st_text = st_text[len(prefix):]
                    break

            stage_text = self.lifecycle_label(
                acc.get("lifecycle_stage")
            )

            if acc.get("client_profile_status") == "needs_review":
                row_tag = "technical"
            elif st.startswith("🟢"):
                row_tag = "valid"
            elif st.startswith("🟡"):
                row_tag = "limited"
            elif st.startswith("🟠"):
                row_tag = "technical"
            elif st.startswith("🔴"):
                row_tag = "invalid"
            else:
                row_tag = "unchecked"

            stripe_tag = (
                "stripe_odd"
                if row_index % 2
                else "stripe_even"
            )

            rows.append((
                str(acc["id"]),
                (
                    acc.get("phone", ""),
                    ACCOUNT_FOLDERS.get(
                        acc.get("folder"),
                        acc.get("folder", ""),
                    ),
                    ACCOUNT_STATES.get(
                        acc.get("operator_state"),
                        acc.get("operator_state", ""),
                    ),
                    (
                        f"{self.account_age_days(acc)} д. · "
                        f"день {self.account_day_number(acc)}"
                    ),
                    acc.get("country", ""),
                    self.account_export_label(acc),
                    stage_text,
                    self.lifecycle_progress_text(acc),
                    (
                        f"{int(acc.get('health_score', 0) or 0)} · "
                        f"{acc.get('health_label', '—')}"
                    ),
                    st_text,
                    p_display,
                ),
                (row_tag, stripe_tag),
            ))

        if lifecycle_changed or client_profiles_changed or health_changed:
            self.persist_config()

        self.update_dashboard()
        self._schedule_ui_state_save()

        signature = tuple(
            (
                iid,
                tuple(str(value) for value in values),
                tuple(tags),
            )
            for iid, values, tags in rows
        )
        if signature == self._account_render_signature:
            return

        self._account_render_signature = signature

        try:
            selected_ids = tuple(self.accounts_tree.selection())
            current_yview = self.accounts_tree.yview()
            yview_start = (
                float(current_yview[0])
                if current_yview
                else 0.0
            )
        except tk.TclError:
            selected_ids = ()
            yview_start = 0.0

        self._account_render_generation += 1
        generation = self._account_render_generation

        if self._account_render_after_id is not None:
            try:
                self.after_cancel(self._account_render_after_id)
            except tk.TclError:
                pass
            self._account_render_after_id = None

        self._account_render_after_id = self.after(
            1,
            lambda: self._render_account_rows_chunked(
                rows,
                generation,
                selected_ids,
                yview_start,
                0,
            ),
        )

    def _schedule_account_filter_refresh(self):
        if self._account_filter_after_id is not None:
            try:
                self.after_cancel(self._account_filter_after_id)
            except tk.TclError:
                pass
        self._account_filter_after_id = self.after(160, self._run_account_filter_refresh)

    def _run_account_filter_refresh(self):
        self._account_filter_after_id = None
        self._reset_account_page()

    def _reset_account_page(self):
        self._account_page = 0
        self.refresh_accounts(sync_disk=False)

    def _change_account_page_size(self):
        try:
            self.config_data["account_page_size"] = max(1, int(self.page_size_var.get()))
            self.persist_config()
        except (TypeError, ValueError):
            self.page_size_var.set("100")
        self._reset_account_page()

    def _previous_account_page(self):
        if self._account_page > 0:
            self._account_page -= 1
            self.refresh_accounts(sync_disk=False)

    def _next_account_page(self):
        self._account_page += 1
        self.refresh_accounts(sync_disk=False)

    def _sort_accounts(self, column):
        if self._sort_column == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_column = column
            self._sort_reverse = False
        self._account_page = 0
        self.refresh_accounts(sync_disk=False)

    def save_account_entry(self, entry, refresh=True):
        # Every account has one real-time age anchor shared by all subsystems.
        self.account_age_anchor_epoch(entry)
        with self._state_lock:
            existing = self.config_data.get("accounts", [])
            for i, acc in enumerate(existing):
                if str(acc.get("id")) == str(entry["id"]):
                    merged = {**acc, **entry}
                    existing[i] = merged
                    # One row, not the whole table plus a full JSON mirror.
                    self.store.upsert_account(merged)
                    self._write_config_mirror()
                    break
            else:
                existing.append(entry)
                self.config_data["accounts"] = existing
                self.store.upsert_account(entry)
                self._write_config_mirror()
        # File I/O for the sheet ledger stays outside the state lock.
        self._sync_account_sheet_ledger(existing)
        if refresh:
            self.after(0, self.refresh_accounts)

    @staticmethod
    def _transaction_record_accounts(record):
        accounts = record.get("accounts")
        if isinstance(accounts, list):
            return [dict(item) for item in accounts if isinstance(item, dict)]
        account = record.get("account")
        return [dict(account)] if isinstance(account, dict) else []

    def _restore_accounts_from_records(self, records):
        existing = self.config_data.setdefault("accounts", [])
        known_ids = {str(item.get("id", "")) for item in existing}
        changed = False
        for record in records:
            for account in self._transaction_record_accounts(record):
                account_id = str(account.get("id", ""))
                if account_id and account_id not in known_ids:
                    existing.append(account)
                    known_ids.add(account_id)
                    changed = True
        return changed

    def _recover_interrupted_file_transactions(self):
        """Rollback interrupted delete/quarantine/restore operations before disk sync."""
        recovered = 0
        for pending_dir in sorted(QUARANTINE_DIR.glob(".delete_pending_*")):
            if not pending_dir.is_dir():
                continue
            if (pending_dir / "COMMIT_READY").exists():
                shutil.rmtree(pending_dir, ignore_errors=True)
                continue
            manifest_path = pending_dir / "manifest.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                records = [item for item in manifest.get("records", []) if isinstance(item, dict)]
                for record in reversed(records):
                    success, reason = self._restore_record_files_sync(record, pending_dir)
                    if not success and reason != "Файл с таким именем уже существует":
                        raise RuntimeError(reason)
                logical_accounts = [
                    dict(item) for item in manifest.get("accounts", [])
                    if isinstance(item, dict)
                ]
                restore_records = list(records)
                if logical_accounts:
                    restore_records.append({"accounts": logical_accounts})
                if self._restore_accounts_from_records(restore_records):
                    self.persist_config(create_snapshot=True)
                shutil.rmtree(pending_dir)
                recovered += len(records)
            except Exception as exc:
                self.log(f"⚠️ Не удалось восстановить незавершённое удаление {pending_dir.name}: {exc}")

        for manifest_path in sorted(QUARANTINE_DIR.glob("cleanup_*/manifest.json")):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            records = [item for item in manifest.get("records", []) if isinstance(item, dict)]
            state = str(manifest.get("state", "committed"))
            changed = False
            if state == "staging":
                transaction_error = ""
                for record in reversed(records):
                    success, reason = self._restore_record_files_sync(record, manifest_path.parent)
                    if not success:
                        transaction_error = reason
                        break
                if transaction_error:
                    self.log(
                        f"⚠️ Не удалось откатить незавершённую Корзину "
                        f"{manifest_path.parent.name}: {transaction_error}"
                    )
                    continue
                changed = self._restore_accounts_from_records(records)
                if changed:
                    try:
                        self.persist_config(create_snapshot=True)
                    except Exception as exc:
                        self.log(
                            f"⚠️ Восстановленные записи не сохранены "
                            f"{manifest_path.parent.name}: {exc}"
                        )
                        continue
                manifest["state"] = "rolled_back_after_crash"
                save_json(manifest_path, manifest)
                recovered += len(records)
                changed = False
            elif state == "committed":
                for record in records:
                    if record.get("restored_at") or record.get("restore_skipped_at"):
                        continue
                    account_records = self._transaction_record_accounts(record)
                    if not account_records:
                        continue
                    try:
                        destinations = self._session_artifact_paths(
                            account_records[0].get("session", "")
                        )
                    except ValueError:
                        continue
                    source_dir = manifest_path.parent / str(record.get("directory", ""))
                    if any(path.is_file() for path in destinations) and not any(
                        (source_dir / str(name)).is_file() for name in record.get("files", [])
                    ):
                        changed = self._restore_accounts_from_records([record]) or changed
                        record["restored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        record["restored_after_crash"] = True
                        recovered += 1
                if changed:
                    save_json(manifest_path, manifest)
            if changed:
                try:
                    self.persist_config(create_snapshot=True)
                except Exception as exc:
                    self.log(
                        f"⚠️ Восстановленные записи не сохранены "
                        f"{manifest_path.parent.name}: {exc}"
                    )
        if recovered:
            self.log(f"↩ Восстановлено операций после аварийного завершения: {recovered}.")
        
    def delete_account(self):
        if self._cleanup_pause_active or self._export_pause_active:
            return messagebox.showinfo(
                "Фоновая операция",
                "Сначала завершите обслуживание базы или экспорт."
            )
        if self._safe_mode_running or self.auth._ai_responder_running:
            return messagebox.showinfo(
                "Сначала остановите автопилот",
                "Удаление session доступно только после остановки автопилота и AI."
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")
        if self._delete_account_running:
            return messagebox.showinfo("Удаление выполняется", "Дождитесь завершения текущего удаления.")
        selected = self.accounts_tree.selection()
        if not selected:
            return messagebox.showwarning("Аккаунт не выбран", "Сначала выберите аккаунт в таблице.")
        acc_id = selected[0]
        acc = next((a for a in self.config_data.get("accounts", []) if str(a["id"]) == str(acc_id)), None)
        if acc and messagebox.askyesno(
            "Удалить аккаунт навсегда?",
            f"Аккаунт: {acc.get('phone') or 'без номера'}\n\n"
            "Запись и файлы Session будут удалены без возможности восстановления. "
            "Для временного удаления используйте «Инструменты → Корзина».",
            icon="warning",
        ):
            self._delete_account_running = True
            async def _task():
                pending_dir = QUARANTINE_DIR / f".delete_pending_{uuid.uuid4().hex}"
                pending_dir.mkdir(parents=True, exist_ok=False)
                manifest_path = pending_dir / "manifest.json"
                manifest = {
                    "version": 3,
                    "kind": "single_delete",
                    "accounts": [dict(acc)],
                    "records": [],
                }
                save_json(manifest_path, manifest)
                original_accounts = list(self.config_data.get("accounts", []))
                try:
                    await self.auth.release_account_client(acc.get("session"))
                    same_session = [
                        item for item in self.config_data.get("accounts", [])
                        if str(item.get("session", "")) == str(acc.get("session", ""))
                        and str(item.get("id")) != str(acc_id)
                    ]
                    if not same_session:
                        record = await asyncio.to_thread(
                            self._move_account_to_quarantine_sync, acc, pending_dir
                        )
                        manifest["records"].append(record)
                        save_json(manifest_path, manifest)
                    self.config_data["accounts"] = [
                        a for a in original_accounts if str(a.get("id")) != str(acc_id)
                    ]
                    self.persist_config(create_snapshot=True)
                    (pending_dir / "COMMIT_READY").write_text(
                        time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8"
                    )
                    await asyncio.to_thread(shutil.rmtree, pending_dir, True)
                    self.audit_event("account_deleted", acc, {"shared_session_kept": bool(same_session)})
                    self.after(0, self.refresh_accounts)
                except Exception as exc:
                    self.config_data["accounts"] = original_accounts
                    for record in reversed(manifest.get("records", [])):
                        try:
                            await asyncio.to_thread(
                                self._restore_record_files_sync, record, pending_dir
                            )
                        except Exception:
                            pass
                    try:
                        self.persist_config(create_snapshot=True)
                        await asyncio.to_thread(shutil.rmtree, pending_dir, True)
                    except Exception:
                        pass
                    self.log(f"❌ [{acc.get('phone')}] Удаление не выполнено: {exc}")
                    self.after(0, lambda error=str(exc): messagebox.showerror("Ошибка удаления", error))
                finally:
                    self._delete_account_running = False

            future = bg_worker.submit(_task())
            self._track_background_future("_delete_account_running", future)

    def clear_selected_account_pause(self):
        selected = self.accounts_tree.selection()
        if not selected:
            return messagebox.showwarning("Внимание", "Выберите аккаунт.")
        acc = next(
            (a for a in self.config_data.get("accounts", []) if str(a.get("id")) == str(selected[0])),
            None
        )
        if not acc or not acc.get("outbound_paused"):
            return messagebox.showinfo("Информация", "У выбранного аккаунта нет активной исходящей паузы.")

        if acc.get("outbound_pause_reason") == "DuplicateTelegramAccount":
            return messagebox.showwarning(
                "Дубликат Telegram-аккаунта",
                "Эту защитную паузу нельзя снять вручную. Удалите лишнюю Session-запись; "
                "оставшаяся запись будет освобождена при следующей проверке базы.",
            )

        if acc.get("outbound_pause_reason") == "FloodWait":
            allowed, reason = self.auth.can_run_outbound(acc)
            if not allowed:
                return messagebox.showwarning("FloodWait активен", reason)
            return messagebox.showinfo("Готово", "Срок FloodWait закончился; пауза снята автоматически.")

        if not messagebox.askyesno(
            "Ручная проверка",
            "Снимайте паузу только после проверки аккаунта в официальном Telegram. "
            "После снятия запустите проверку базы; до неё исходящие действия останутся недоступны."
        ):
            return
        acc["outbound_paused"] = False
        acc.pop("outbound_pause_reason", None)
        acc.pop("cooldown_until", None)
        acc["manual_review_required"] = False
        acc["status"] = "⚪ Не проверен"
        self.save_account_entry(acc)

    def set_selected_account_twofa_password(self):
        if self._cleanup_pause_active or self._export_pause_active:
            return self._open_prerequisite_window(
                title="🔑 Указать существующий пароль 2FA",
                heading="Фоновая операция ещё выполняется",
                message="Сначала завершите обслуживание базы или экспорт.",
                disabled_action_text="Сохранить пароль",
            )
        if self._safe_mode_running:
            return self._open_prerequisite_window(
                title="🔑 Указать существующий пароль 2FA",
                heading="Автопилот ещё работает",
                message="Чтобы изменить текущий пароль 2FA, сначала остановите автопилот.",
                disabled_action_text="Сохранить пароль",
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return self._open_prerequisite_window(
                title="🔑 Указать существующий пароль 2FA",
                heading="Задача ещё выполняется",
                message=f"Сначала завершите: {blocking_task}.",
                disabled_action_text="Сохранить пароль",
            )
        selected = self.accounts_tree.selection()
        if not selected:
            return self._open_account_selection_prerequisite(
                title="🔑 Указать существующий пароль 2FA",
                heading="Аккаунт не выбран",
                message="Выберите один аккаунт, для которого нужно сохранить действующий пароль 2FA.",
                disabled_action_text="Сохранить пароль",
            )
        acc = next(
            (a for a in self.config_data.get("accounts", []) if str(a.get("id")) == str(selected[0])),
            None
        )
        if not acc:
            return self._open_account_selection_prerequisite(
                title="🔑 Указать существующий пароль 2FA",
                heading="Аккаунт больше не найден",
                message="Обновите выбор в таблице: запись могла быть удалена или список уже изменился.",
                disabled_action_text="Сохранить пароль",
            )

        win = self._create_toplevel()
        win.title("🔑 Указать существующий пароль 2FA")
        self._size_dialog(win, width_ratio=0.40, height_ratio=0.34, max_width=660, max_height=360, min_width=520, min_height=270)
        win.transient(self)
        win.focus_set()
        win.grab_set()
        password_var = tk.StringVar()
        ttk.Label(
            win,
            text=(
                "Введите пароль, который уже действует в Telegram на этом аккаунте. "
                "Это нужно только если 2FA уже включена, а менеджер пока не знает пароль. "
                "После сохранения менеджер сможет использовать его при дальнейшей замене 2FA."
            ),
            wraplength=350
        ).pack(anchor="w", padx=18, pady=(15, 8))
        ttk.Entry(win, textvariable=password_var, show="*").pack(fill="x", padx=18, pady=4)

        def save_password():
            current_password = password_var.get()
            if not current_password:
                return messagebox.showwarning("Внимание", "Введите текущий пароль 2FA.", parent=win)
            acc["twoFA"] = current_password
            acc["twofa_password_known"] = True
            acc["twofa_managed"] = False
            acc["twofa_managed_verified"] = False
            self.update_account_lifecycle(acc)
            self.save_account_entry(acc)
            self.audit_event("twofa_current_password_supplied", acc, {})
            self.log(f"🔑 [{acc.get('phone')}] Существующий пароль 2FA сохранён для дальнейшего управления.")
            win.destroy()

        ttk.Button(win, text="Сохранить", style="Accent.TButton", command=save_password).pack(fill="x", padx=18, pady=10)

    def check_selected_account_health(self):
        accounts = self.selected_accounts()
        if not accounts:
            return messagebox.showinfo(
                "Проверка Session и здоровья",
                "Выберите один или несколько аккаунтов в таблице.",
            )
        if self._safe_mode_running:
            return messagebox.showinfo(
                "Автопилот работает",
                "Для отдельной ручной проверки выбранных аккаунтов сначала остановите Автопилот.",
            )

        async def task():
            await self._perform_bulk_health_check(automatic=False, accounts=accounts)

        return self._submit_unique_background(
            "_health_check_running", "ручная проверка выбранных аккаунтов", task()
        )

    def manual_setup_selected_profiles(self):
        accounts = self.selected_accounts()
        if not accounts:
            return messagebox.showinfo(
                "Ручное оформление профиля",
                "Выберите один или несколько аккаунтов в таблице.",
            )
        if not messagebox.askyesno(
            "Оформить выбранные профили?",
            f"Оформить сейчас выбранных аккаунтов: {len(accounts)}?\n\n"
            "Будут использованы текущие правила из ⚙ Настройки. "
            "Ручной запуск не изменяет глобальные сроки Автопилота.",
        ):
            return False
        return self._start_profile_setup(accounts, operation_label="Ручное оформление профилей")

    def manual_setup_selected_twofa(self):
        accounts = self.selected_accounts()
        if not accounts:
            return messagebox.showinfo(
                "Ручная установка 2FA",
                "Выберите один или несколько аккаунтов в таблице.",
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo(
                "Задача уже выполняется", f"Сначала завершите: {blocking_task}."
            )
        if self._safe_mode_running:
            return messagebox.showinfo(
                "Автопилот работает",
                "Для ручной установки 2FA сначала остановите Автопилот.",
            )
        if self._cleanup_pause_active or self._export_pause_active:
            return messagebox.showinfo(
                "Фоновая операция",
                "Сначала завершите обслуживание базы или экспорт.",
            )
        valid_accounts = [
            account for account in accounts
            if str(account.get("status", "")).startswith("🟢")
        ]
        if not valid_accounts:
            return messagebox.showwarning(
                "Нет готовых аккаунтов",
                "Сначала выполните проверку Session. Для изменения 2FA нужен статус «Валид».",
            )
        if not messagebox.askyesno(
            "Установить 2FA сейчас?",
            f"Проверить и установить настроенную 2FA сейчас для аккаунтов: {len(valid_accounts)}?\n\n"
            "Будет использован пароль и остальные правила из ⚙ Настройки. "
            "Это ручной запуск и он не ждёт возрастной порог Автопилота.",
        ):
            return False

        async def task():
            self.log(f"🔐 Ручная проверка/установка 2FA: {len(valid_accounts)} аккаунтов...")

            async def setup_one(acc):
                if self.config_data.get("test_mode", False):
                    self.log(f"🧪 [{acc.get('phone')}] Тест: ручная 2FA не отправлена в Telegram.")
                    self.audit_event("manual_twofa_preview", acc, {})
                    return
                allowed, reason = self.auth.can_run_outbound(acc)
                if not allowed:
                    self.log(f"⏸ [{acc.get('phone')}] Ручная 2FA пропущена: {reason}")
                    return
                try:
                    async with self.auth.account_client(acc) as client:
                        result = await self._apply_configured_twofa(client, acc)
                    self.update_account_lifecycle(acc, save=True)
                    if result == "current_password_required":
                        self.audit_event("manual_twofa_current_password_required", acc, {})
                        self.log(
                            f"🔑 [{acc.get('phone')}] Нужен текущий пароль существующей 2FA."
                        )
                    elif result == "already_configured":
                        self.audit_event("manual_twofa_already_configured", acc, {})
                        self.log(f"🔒 [{acc.get('phone')}] Нужная 2FA уже настроена.")
                    else:
                        self.audit_event("manual_twofa_set", acc, {})
                        self.log(f"🔒 [{acc.get('phone')}] 2FA установлена вручную.")
                except TWOFA_PASSWORD_ERRORS:
                    acc["twoFA"] = ""
                    acc["twofa_password_known"] = False
                    acc["twofa_managed"] = False
                    acc["twofa_managed_verified"] = False
                    self.update_account_lifecycle(acc, save=True)
                    self.audit_event("manual_twofa_current_password_invalid", acc, {})
                    self.log(f"🔑 [{acc.get('phone')}] Сохранённый текущий пароль 2FA не подошёл.")
                except Exception as exc:
                    self.auth.save_error_status(acc, exc)
                    self.log(f"⚠️ [{acc.get('phone')}] Ошибка ручной установки 2FA: {exc}")

            await self._run_accounts_parallel(valid_accounts, setup_one, "Ручная 2FA")
            self.persist_config()
            self._sync_autopilot_schedule()
            if not self._closing:
                self.after(0, self.refresh_accounts)
                self.after(0, self.update_dashboard)
            self.log("✅ Ручная проверка/установка 2FA завершена.")

        return self._submit_unique_background(
            "_twofa_running", "ручная установка 2FA", task()
        )

    def manual_run_selected_contact_operation(self):
        accounts = self.selected_accounts()
        if not accounts:
            return messagebox.showinfo(
                "Контакты — ручной запуск",
                "Выберите один или несколько аккаунтов в таблице.",
            )
        if self._safe_mode_running:
            return messagebox.showinfo(
                "Автопилот работает",
                "Для отдельного ручного запуска контактной операции сначала остановите Автопилот.",
            )
        self._sync_contact_queue_accounts(force=True)
        if not any(
            op.status.value in {"pending", "failed"} and op.attempts < self.contact_queue.max_attempts
            for op in self.contact_queue.state.operations
        ):
            return messagebox.showinfo(
                "Нет взаимных пар",
                "Сейчас нет ожидающих взаимных пар между подходящими активными аккаунтами.",
            )

        eligible = []
        blocked = []
        for acc in accounts:
            queue_id = contact_queue_account_id(acc)
            if not queue_id:
                blocked.append(f"{acc.get('phone') or acc.get('id')}: нет ID очереди")
                continue
            ready, due_at, reason = self._contact_lifecycle_ready(acc)
            if not ready:
                suffix = f" до {due_at:%d.%m %H:%M}" if due_at is not None else ""
                blocked.append(f"{acc.get('phone') or queue_id}: {reason}{suffix}")
                continue
            eligible.append((acc, queue_id))

        if not eligible:
            details = "\n".join(blocked[:8])
            return messagebox.showinfo(
                "Контактная операция пока недоступна",
                "Для выбранных аккаунтов сейчас нет разрешённой контактной операции."
                + (f"\n\n{details}" if details else ""),
            )
        if not messagebox.askyesno(
            "Выполнить контактную операцию?",
            f"Попробовать выполнить по одной следующей разрешённой операции для аккаунтов: {len(eligible)}?\n\n"
            "Для каждой пары будут проверены оба аккаунта: дневной лимит, таймер, GEO, возраст и 2FA. "
            "При успехе оба аккаунта добавят друг друга в контакты.",
        ):
            return False

        async def task():
            self.log(f"👥 Ручной запуск следующей контактной операции: {len(eligible)} аккаунтов...")
            results = {"success": 0, "timer": 0, "daily_limit": 0, "deferred": 0, "empty": 0, "paused": 0, "failed": 0, "other": 0}
            for acc, queue_id in eligible:
                try:
                    result = await self.contact_queue.run_one_for_account_async(
                        queue_id, self._execute_contact_queue_operation
                    )
                    key = str(result.get("result") or "other")
                    results[key if key in results else "other"] += 1
                    if key == "success":
                        self.log(f"✓ [{acc.get('phone')}] Ручная контактная операция выполнена.")
                    elif key == "timer":
                        self.log(f"⏳ [{acc.get('phone')}] Контактная операция ждёт таймер очереди.")
                    elif key == "daily_limit":
                        self.log(f"⏳ [{acc.get('phone')}] Дневной лимит контактов уже исчерпан.")
                    elif key == "deferred":
                        self.log(f"⏳ [{acc.get('phone')}] Взаимная пара отложена: {result.get('error', '')}")
                    elif key == "empty":
                        self.log(f"ℹ️ [{acc.get('phone')}] В очереди нет ожидающих контактов.")
                    elif key == "paused":
                        self.log(f"⏸ [{acc.get('phone')}] Очередь контактов находится на паузе.")
                    elif key == "failed":
                        self.log(f"⚠️ [{acc.get('phone')}] Контактная операция завершилась ошибкой: {result.get('error', '')}")
                except Exception as exc:
                    results["failed"] += 1
                    self.log(f"⚠️ [{acc.get('phone')}] Ошибка ручной контактной операции: {exc}")
            self.persist_config()
            self._sync_autopilot_schedule()
            if not self._closing:
                self.after(0, self.refresh_accounts)
                self.after(0, self.update_dashboard)
                self.after(0, lambda: messagebox.showinfo(
                    "Контактная операция завершена",
                    f"Успешно: {results['success']}\n"
                    f"Ожидают таймер: {results['timer']}\n"
                    f"Дневной лимит: {results['daily_limit']}\n"
                    f"Нет задач: {results['empty']}\n"
                    f"Пауза: {results['paused']}\n"
                    f"Ошибки: {results['failed'] + results['other']}",
                ))

        return self._submit_unique_background(
            "_contact_queue_running", "ручная контактная операция", task()
        )

    def open_account_actions(self):
        """Show selected-account commands as a readable themed window."""
        selected_count = len(self.selected_accounts())
        win = self._create_toplevel()
        win.title("Управление аккаунтами")
        self._size_dialog(win, width_ratio=0.68, height_ratio=0.78, max_width=1120, max_height=860, min_width=900, min_height=700)
        self._set_adaptive_minsize(win, 740, 560)
        win.transient(self)
        win.focus_set()
        win.grab_set()

        root = ttk.Frame(win, padding=16)
        root.pack(fill="both", expand=True)
        ttk.Label(root, text="Управление аккаунтами", style="Title.TLabel").pack(anchor="w")
        selection_text = (
            f"Сейчас выбрано аккаунтов: {selected_count}. Выберите нужный раздел ниже."
            if selected_count
            else "Аккаунты не выбраны. Закройте окно, отметьте строки в таблице и откройте его снова."
        )
        ttk.Label(root, text=selection_text, wraplength=700).pack(
            anchor="w", fill="x", pady=(4, 10)
        )

        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True)
        tab_checks = ttk.Frame(notebook, padding=12)
        tab_profile = ttk.Frame(notebook, padding=12)
        tab_manage = ttk.Frame(notebook, padding=12)
        notebook.add(tab_checks, text="🩺 Проверка и состояние")
        notebook.add(tab_profile, text="⚡ Разовые действия")
        notebook.add(tab_manage, text="🗂️ Управление и файлы")

        def launch(command):
            win.destroy()
            self.after_idle(command)

        def add_action(parent, row, title, description, command, requirement="one_or_more"):
            enabled = (
                requirement == "always"
                or requirement == "one_or_more" and selected_count >= 1
                or requirement == "exactly_one" and selected_count == 1
            )
            button = ttk.Button(
                parent,
                text=title,
                command=lambda cmd=command: launch(cmd),
                state="normal" if enabled else "disabled",
                width=32,
            )
            button.grid(row=row, column=0, sticky="ew", padx=(0, 12), pady=7)
            ttk.Label(parent, text=description, wraplength=405).grid(
                row=row, column=1, sticky="w", pady=7
            )

        for tab in (tab_checks, tab_profile, tab_manage):
            tab.columnconfigure(0, weight=0)
            tab.columnconfigure(1, weight=1)

        add_action(
            tab_checks, 0, "🩺 Проверить Session и здоровье",
            "Проверит, входит ли аккаунт в Telegram, работает ли Session и прокси, есть ли 2FA и ошибки. Ничего в профиле не меняет.",
            self.check_selected_account_health,
        )
        add_action(
            tab_checks, 1, "Проверить ограничения",
            "Проверит @SpamBot и системные ограничения Telegram. Если найдёт проблему, исходящие действия останутся на паузе.",
            self.check_selected_spam_restrictions,
        )
        add_action(
            tab_checks, 2, "🕘 История аккаунта",
            "Откроет журнал выбранного аккаунта: проверки, ошибки, смены состояния и другие события.",
            self.show_selected_account_history, "exactly_one",
        )
        add_action(
            tab_checks, 3, "⏯️ Снять исходящую паузу",
            "Снимет ручную паузу после проверки причины. FloodWait и защиту от дубликата эта кнопка не обходит.",
            self.clear_selected_account_pause, "exactly_one",
        )

        add_action(
            tab_profile, 0, "🎨 Оформить профиль сейчас",
            "Сразу применит имя, BIO, username, аватар и приватность по общим настройкам. Дня Автопилота не ждёт.",
            self.manual_setup_selected_profiles,
        )
        add_action(
            tab_profile, 1, "🔐 Установить / обновить 2FA сейчас",
            "Сразу проверит 2FA и применит настроенный пароль. Дня Автопилота не ждёт.",
            self.manual_setup_selected_twofa,
        )
        add_action(
            tab_profile, 2, "👥 Добавить следующий контакт сейчас",
            "Попробует добавить по одному следующему контакту каждому выбранному аккаунту. Возраст, 2FA, GEO, лимит и таймер сохраняются.",
            self.manual_run_selected_contact_operation,
        )
        add_action(
            tab_profile, 3, "🔑 Указать существующий пароль 2FA",
            "Нужно только если 2FA уже включена, а менеджер не знает действующий пароль. Сохранит его для дальнейшего управления 2FA.",
            self.set_selected_account_twofa_password, "exactly_one",
        )

        add_action(
            tab_manage, 0, "🌐 Прокси аккаунта",
            "Покажет текущий прокси выбранного аккаунта и позволит заменить его.",
            self.change_selected_account_proxy, "exactly_one",
        )
        add_action(
            tab_manage, 1, "Сменить IP прокси",
            "Запросит новый персональный IP для выбранного аккаунта на его Sticky-прокси. GEO не меняется.",
            self.rotate_selected_account_proxy, "exactly_one",
        )
        add_action(
            tab_manage, 2, "🗂️ Массовое управление",
            "Позволит изменить папку, состояние, прокси или теги сразу у всех выбранных аккаунтов.",
            self.open_bulk_account_manager,
        )
        add_action(
            tab_manage, 3, "Создать Session JSON",
            "Создаст рядом с Session JSON с данными клиента, устройства, GEO и прокси для переноса или экспорта.",
            self.generate_selected_session_json,
        )
        add_action(
            tab_manage, 4, "Удалить выбранный аккаунт…",
            "Полностью удалит запись и её рабочую Session. Это необратимо; для временного удаления используйте Корзину.",
            self.delete_account, "exactly_one",
        )

        footer = ttk.Frame(root)
        footer.pack(fill="x", pady=(12, 0))
        if not selected_count:
            ttk.Label(
                footer, text="Недоступные кнопки включатся после выбора аккаунтов в таблице."
            ).pack(side="left")
        ttk.Button(footer, text="Закрыть", command=win.destroy).pack(side="right")

    def open_manual_add(self):
        if (
            self._safe_mode_running or self.auth._ai_responder_running
            or self._cleanup_pause_active or self._export_pause_active
        ):
            return self._open_prerequisite_window(
                title="Добавить или импортировать аккаунт",
                heading="Фоновая работа ещё выполняется",
                message="Перед добавлением аккаунта выключите автопилот и AI и завершите обслуживание.",
                disabled_action_text="Добавить / импортировать",
            )
        if self._manual_login_running:
            return self._open_prerequisite_window(
                title="Добавить или импортировать аккаунт",
                heading="Вход уже выполняется",
                message="Завершите текущий вход по номеру телефона или отмените его в окне кода.",
                disabled_action_text="Начать ещё один вход",
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return self._open_prerequisite_window(
                title="Добавить или импортировать аккаунт",
                heading="Задача ещё выполняется",
                message=f"Сначала завершите: {blocking_task}.",
                disabled_action_text="Добавить / импортировать",
            )
        win = self._create_toplevel()
        win.title("Добавить или импортировать аккаунт")
        self._size_dialog(win, width_ratio=0.58, height_ratio=0.68, max_width=940, max_height=760, min_width=800, min_height=600)
        self._set_adaptive_minsize(win, 620, 470)
        win.transient(self)
        win.focus_set()
        win.grab_set()

        root = ttk.Frame(win, padding=18)
        root.pack(fill="both", expand=True)
        ttk.Label(
            root, text="Добавить или импортировать аккаунт", style="Title.TLabel"
        ).pack(anchor="w")
        ttk.Label(
            root,
            text=(
                "Выберите способ добавления. Для нового входа понадобится номер телефона и код, "
                "который Telegram может прислать в приложение на другом устройстве или по СМС."
            ),
            wraplength=630,
        ).pack(anchor="w", fill="x", pady=(4, 12))

        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True)
        phone_tab = ttk.Frame(notebook, padding=16)
        import_tab = ttk.Frame(notebook, padding=16)
        notebook.add(phone_tab, text="Вход по номеру")
        notebook.add(import_tab, text="Готовая Session / TData")

        phone_tab.columnconfigure(1, weight=1)
        phone_var = tk.StringVar()
        account_name_var = tk.StringVar()
        preview_var = tk.StringVar(value="Страна и правила подключения появятся после ввода номера.")
        ttk.Label(phone_tab, text="Номер телефона:").grid(row=0, column=0, sticky="w", pady=7)
        phone_entry = ttk.Entry(phone_tab, textvariable=phone_var)
        phone_entry.grid(row=0, column=1, sticky="ew", pady=7)
        ttk.Label(
            phone_tab, text="Формат: +380501234567 — пробелы и скобки можно не вводить."
        ).grid(row=1, column=1, sticky="w", pady=(0, 7))
        ttk.Label(phone_tab, text="Название в таблице:").grid(row=2, column=0, sticky="w", pady=7)
        ttk.Entry(phone_tab, textvariable=account_name_var).grid(
            row=2, column=1, sticky="ew", pady=7
        )
        ttk.Label(
            phone_tab, text="Необязательно. Если оставить пустым, будет использовано имя из Telegram."
        ).grid(row=3, column=1, sticky="w", pady=(0, 9))

        preview_box = ttk.LabelFrame(phone_tab, text="Что произойдёт дальше", padding=12)
        preview_box.grid(row=4, column=0, columnspan=2, sticky="nsew", pady=(8, 12))
        ttk.Label(preview_box, textvariable=preview_var, wraplength=565).pack(
            anchor="w", fill="x"
        )
        ttk.Label(
            preview_box,
            text=(
                "1. Программа определит страну по номеру.\n"
                "2. Выберет доступный прокси по GEO согласно настройкам.\n"
                "3. Telegram запросит код, а при необходимости — облачный пароль 2FA.\n"
                "4. После входа аккаунт появится в таблице и будет готов к проверке."
            ),
            wraplength=565,
        ).pack(anchor="w", fill="x", pady=(8, 0))

        def normalized_phone():
            raw_phone = phone_var.get().strip()
            digits = "".join(char for char in raw_phone if char.isdigit())
            return f"+{digits}" if raw_phone.startswith("+") and digits else ""

        def update_preview(*_args):
            phone = normalized_phone()
            digits = "".join(char for char in phone if char.isdigit())
            if not phone or not 7 <= len(digits) <= 15:
                preview_var.set("Введите полный номер с плюсом, чтобы проверить страну и настройки.")
                return
            existing = next(
                (
                    account for account in self.config_data.get("accounts", [])
                    if "".join(char for char in str(account.get("phone", "")) if char.isdigit())
                    == digits
                ),
                None,
            )
            if existing:
                preview_var.set(
                    "Этот номер уже есть в базе: "
                    f"{existing.get('phone') or existing.get('session')}. Повторный вход не нужен."
                )
                return
            country = detect_country_by_phone(phone)
            auto_proxy = bool(self.config_data.get("proxy_auto_assign_by_geo", True))
            proxy_required = bool(self.config_data.get("proxy_require_for_new_accounts", False))
            if auto_proxy and proxy_required:
                proxy_note = "Прокси будет выбран автоматически по GEO; прямой вход запрещён."
            elif auto_proxy:
                proxy_note = "Прокси будет выбран автоматически по GEO, если доступен."
            elif proxy_required:
                proxy_note = (
                    "Автоназначение прокси выключено, но прямой вход запрещён. "
                    "Сначала исправьте настройки прокси."
                )
            else:
                proxy_note = "Автоназначение прокси выключено; вход будет выполнен напрямую."
            preview_var.set(f"Определённая страна: {country}. {proxy_note}")

        phone_var.trace_add("write", update_preview)

        def start_login(_event=None):
            if notebook.select() != str(phone_tab):
                return "break"
            phone = phone_var.get().strip()
            digits = "".join(char for char in phone if char.isdigit())
            if not phone.startswith("+") or not 7 <= len(digits) <= 15:
                return messagebox.showwarning(
                    "Некорректный номер",
                    "Введите номер с плюсом, например +380501234567.",
                    parent=win
                )
            normalized = f"+{digits}"
            existing = next(
                (
                    account for account in self.config_data.get("accounts", [])
                    if "".join(char for char in str(account.get("phone", "")) if char.isdigit())
                    == digits
                ),
                None,
            )
            if existing:
                return messagebox.showinfo(
                    "Аккаунт уже добавлен",
                    f"Номер {normalized} уже есть в таблице.",
                    parent=win,
                )
            if (
                self.config_data.get("proxy_require_for_new_accounts", False)
                and not self.config_data.get("proxy_auto_assign_by_geo", True)
            ):
                return messagebox.showwarning(
                    "Нужно настроить прокси",
                    "Прямой вход запрещён, а автоматическое назначение прокси выключено. "
                    "Включите автоназначение в настройках прокси.",
                    parent=win,
                )
            if self.auth.start_manual_login(
                normalized, account_name_var.get().strip()[:80]
            ):
                win.destroy()

        phone_buttons = ttk.Frame(phone_tab)
        phone_buttons.grid(row=5, column=0, columnspan=2, sticky="ew")
        ttk.Button(phone_buttons, text="Отмена", command=win.destroy).pack(side="right")
        ttk.Button(
            phone_buttons, text="Продолжить вход", style="Accent.TButton",
            command=start_login
        ).pack(side="right", padx=(0, 8))

        ttk.Label(
            import_tab,
            text="Если у вас уже есть авторизованный файл, повторный код входа не требуется.",
            style="Section.TLabel",
            wraplength=590,
        ).pack(anchor="w", fill="x", pady=(0, 12))

        def leave_for(command):
            win.destroy()
            self.after_idle(command)

        session_box = ttk.LabelFrame(import_tab, text="Telethon Session", padding=12)
        session_box.pack(fill="x", pady=(0, 12))
        ttk.Label(
            session_box,
            text=(
                "Выберите один или несколько файлов .session. Если рядом лежит одноимённый "
                ".json, он также будет скопирован. Новые файлы попадут в Unsorted."
            ),
            wraplength=560,
        ).pack(anchor="w", fill="x")
        ttk.Button(
            session_box, text="Выбрать файлы .session",
            command=lambda: leave_for(self.import_session_files)
        ).pack(fill="x", pady=(10, 0))

        tdata_box = ttk.LabelFrame(import_tab, text="Telegram Desktop TData", padding=12)
        tdata_box.pack(fill="x")
        tdata_reason = (
            "Компонент TData не установлен. Его можно добавить повторным запуском START.vbs."
            if not OPENTELE_AVAILABLE else
            "Импорт временно недоступен: строгая политика запрещает прямое соединение конвертера."
            if self.config_data.get("proxy_require_for_new_accounts", False) else
            "Выберите папку tdata. Программа преобразует её в Telethon Session."
        )
        ttk.Label(tdata_box, text=tdata_reason, wraplength=560).pack(anchor="w", fill="x")
        ttk.Button(
            tdata_box,
            text="Выбрать папку tdata",
            command=lambda: leave_for(self.import_tdata_dialog),
            state=(
                "normal"
                if OPENTELE_AVAILABLE
                and not self.config_data.get("proxy_require_for_new_accounts", False)
                else "disabled"
            ),
        ).pack(fill="x", pady=(10, 0))

        phone_entry.focus_set()
        win.bind("<Return>", start_login)

    def show_login_code_dialog(self, phone, login_state, status_text=""):
        win = self._create_toplevel()
        win.title("Подтверждение входа")
        self._size_dialog(win, width_ratio=0.42, height_ratio=0.42, max_width=680, max_height=480, min_width=560, min_height=350)
        self._set_adaptive_minsize(win, 440, 260)
        win.transient(self)
        win.grab_set()

        root = ttk.Frame(win, padding=18)
        root.pack(fill="both", expand=True)
        code_var = tk.StringVar()
        status_var = tk.StringVar(value=str(status_text or ""))
        ttk.Label(root, text="Введите код Telegram", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            root,
            text=(
                f"Номер: {phone}\nКод может прийти в Telegram на другом устройстве или по СМС. "
                "Введите только цифры кода."
            ),
            wraplength=410,
        ).pack(anchor="w", fill="x", pady=(5, 12))
        code_entry = ttk.Entry(root, textvariable=code_var, justify="center", font=("Segoe UI", 13))
        code_entry.pack(fill="x")
        ttk.Label(root, textvariable=status_var).pack(anchor="w", pady=(4, 0))

        def submit_code(_event=None):
            code = re.sub(r"\s+", "", code_var.get())
            if not code or not code.isdigit():
                status_var.set("Введите цифровой код из сообщения Telegram.")
                return
            login_state["code"] = code
            win.destroy()

        def cancel():
            login_state["cancelled"] = True
            win.destroy()

        def resend():
            login_state["resend"] = True
            win.destroy()

        buttons = ttk.Frame(root)
        buttons.pack(fill="x", pady=(14, 0))
        ttk.Button(buttons, text="Отмена", command=cancel).pack(side="right")
        ttk.Button(
            buttons, text="Подтвердить", style="Accent.TButton", command=submit_code
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            buttons, text="Отправить код ещё раз", command=resend
        ).pack(side="left")
        code_entry.focus_set()
        win.bind("<Return>", submit_code)
        win.protocol("WM_DELETE_WINDOW", cancel)

    def show_2fa_dialog(self, login_state, status_text=""):
        win = self._create_toplevel()
        win.title("Пароль 2FA")
        self._size_dialog(win, width_ratio=0.40, height_ratio=0.40, max_width=650, max_height=450, min_width=540, min_height=330)
        self._set_adaptive_minsize(win, 420, 230)
        win.transient(self)
        win.grab_set()

        root = ttk.Frame(win, padding=18)
        root.pack(fill="both", expand=True)
        pwd_var = tk.StringVar()
        show_password_var = tk.BooleanVar(value=False)
        status_var = tk.StringVar(value=str(status_text or ""))
        ttk.Label(root, text="Требуется облачный пароль", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            root,
            text=(
                "Для этого аккаунта включена двухэтапная аутентификация. Введите действующий "
                "облачный пароль Telegram."
            ),
            wraplength=410,
        ).pack(anchor="w", fill="x", pady=(5, 12))
        password_entry = ttk.Entry(root, textvariable=pwd_var, show="*")
        password_entry.pack(fill="x")
        ttk.Checkbutton(
            root,
            text="Показать пароль",
            variable=show_password_var,
            command=lambda: password_entry.configure(show="" if show_password_var.get() else "*"),
        ).pack(anchor="w", pady=(6, 0))
        ttk.Label(root, textvariable=status_var).pack(anchor="w")

        def submit_password(_event=None):
            password = pwd_var.get()
            if not password:
                status_var.set("Введите облачный пароль.")
                return
            login_state["password"] = password
            win.destroy()

        def cancel():
            login_state["cancelled"] = True
            win.destroy()

        buttons = ttk.Frame(root)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="Отмена", command=cancel).pack(side="right")
        ttk.Button(
            buttons, text="Продолжить", style="Accent.TButton", command=submit_password
        ).pack(side="right", padx=(0, 8))
        password_entry.focus_set()
        win.bind("<Return>", submit_password)
        win.protocol("WM_DELETE_WINDOW", cancel)

    def persist_config(self, create_snapshot=False):
        """Commit SQLite first, then refresh the non-authoritative JSON mirror."""
        with self._state_lock:
            snapshot = deepcopy(self.config_data)
            self.store.persist_config(snapshot, create_snapshot=create_snapshot)
            self._write_config_mirror(force=create_snapshot, snapshot=snapshot)
        self._sync_account_sheet_ledger(snapshot.get("accounts", []))

    def _write_config_mirror(self, force=False, snapshot=None):
        """Refresh config.json at a bounded rate instead of on every change.

        SQLite is authoritative, so a mirror up to a minute stale costs nothing
        on restart. A failed write is tolerated and retried on the next call.
        """
        now = time.monotonic()
        if not config_mirror_is_due(self._config_mirror_written_at, now, force):
            return False
        if snapshot is None:
            with self._state_lock:
                snapshot = deepcopy(self.config_data)
        try:
            save_json(CONFIG_FILE, snapshot)
        except Exception as exc:
            # SQLite is authoritative; a failed compatibility mirror must not
            # roll back a successfully committed account/file transaction.
            if hasattr(self, "log_text") and not self._closing:
                self.log(f"⚠️ config.json не обновлён, данные сохранены в SQLite: {exc}")
            return False
        self._config_mirror_written_at = time.monotonic()
        return True

    def _sync_account_sheet_ledger(self, accounts):
        if not hasattr(self, "account_sheet_sync"):
            return
        try:
            sheet_changed = self._capture_account_sheet_ledger(accounts)
            if sheet_changed and not self._closing:
                self._queue_account_sheet_live_sync()
        except Exception as exc:
            if hasattr(self, "log_text") and not self._closing:
                self.log(f"⚠️ История таблицы аккаунтов не обновлена: {exc}")

    def account_events(self, account_id, limit=200):
        """UI reads history through the app boundary, not SQLite directly."""
        try:
            return self.store.events_for_account(account_id, limit=limit)
        except Exception as exc:
            self.log(f"⚠️ История аккаунта недоступна: {exc}")
            return []

    def audit_event(self, event_type, account=None, details=None):
        try:
            safe_details = redact_audit_details(details or {})
            append_audit_event(event_type, account=account, details=details)
            self.store.append_event(event_type, account=account, details=safe_details)
        except Exception as exc:
            self.log(f"⚠️ Не удалось записать аудит: {exc}")

    async def _safe_wait(self, seconds):
        remaining = max(0.0, float(seconds))
        while remaining > 0 and self._safe_mode_running and not self._safe_mode_stop_requested:
            step = min(1.0, remaining)
            await asyncio.sleep(step)
            remaining -= step
        return self._safe_mode_running and not self._safe_mode_stop_requested

    def _account_parallel_limit(self):
        try:
            configured = int(self.config_data.get("ap_batch_size", 10))
        except (TypeError, ValueError):
            configured = 10
        return max(1, configured)

    async def _run_accounts_parallel(self, accounts, worker, label, stop_check=None):
        account_list = list(accounts)
        if not account_list:
            return True
        limit = min(self._account_parallel_limit(), len(account_list))
        semaphore = asyncio.Semaphore(limit)
        self.log(f"⚙️ {label}: до {limit} аккаунтов одновременно.")

        async def run_one(account):
            async with semaphore:
                if callable(stop_check) and stop_check():
                    return True
                job_id = self.store.ensure_job(
                    label, account.get("id", ""),
                    {"phone_suffix": str(account.get("phone", ""))[-4:]},
                    dedupe_key=f"{label}:{account.get('id', '')}",
                    max_attempts=3,
                )
                self.store.start_job(job_id)
                try:
                    async with self.auth.global_operation_slot():
                        await worker(account)
                    self.store.complete_job(job_id)
                    return True
                except Exception as exc:
                    self.store.fail_job(job_id, exc, retry_delay=60)
                    self.log(f"❌ [{account.get('phone')}] {label}: {exc}")
                    return False

        results = await asyncio.gather(*(run_one(account) for account in account_list))
        return all(results)

    def _check_auto_stop_thresholds(self):
        if not self._safe_mode_running:
            return False
        accounts = list(self.config_data.get("accounts", []))
        counts = {
            "banned": sum(
                1 for account in accounts
                if account.get("operator_state") == "banned"
                or account.get("last_error_category") == "banned"
            ),
            "floodwait": sum(
                1 for account in accounts
                if account.get("last_error_category") == "floodwait"
                or str(account.get("status", "")).startswith("🟡 FloodWait")
            ),
            "spam": sum(
                1 for account in accounts
                if account.get("spam_bot_status") in {"limited", "temporary", "permanent"}
                or account.get("restriction_state") == "message_restricted"
            ),
            "proxy": sum(
                1 for account in accounts
                if account.get("last_error_category") in {"proxy", "network"}
            ),
        }
        self._cycle_error_counts = counts
        rules = (
            ("banned", "auto_stop_banned_threshold", "заблокированных аккаунтов"),
            ("spam", "auto_stop_spam_threshold", "ограничений SpamBot"),
            ("floodwait", "auto_stop_floodwait_threshold", "FloodWait"),
            ("proxy", "auto_stop_proxy_error_threshold", "ошибок сети/proxy"),
        )
        for key, setting, label in rules:
            try:
                threshold = max(0, int(self.config_data.get(setting, 0) or 0))
            except (TypeError, ValueError):
                threshold = 0
            if threshold and counts[key] >= threshold:
                self._set_autopilot_desired_running(False)
                self._safe_mode_stop_requested = True
                self.audit_event(
                    "safe_mode_auto_stop",
                    details={"category": key, "count": counts[key], "threshold": threshold},
                )
                self.log(
                    f"🛑 Автостоп: {label} {counts[key]}, порог {threshold}. "
                    "Требуется ручная проверка."
                )
                self.after(0, self._update_autorun_ui)
                return True
        return False

    async def _apply_configured_twofa(self, client, acc):
        target_password = str(self.config_data.get("ap_custom_2fa_pwd", "1") or "1")
        enabled = await self.auth.refresh_twofa_state(client, acc)
        if acc.get("twofa_managed"):
            return "already_configured"
        if enabled:
            current_password = str(acc.get("twoFA", "") or "")
            if not current_password:
                acc["twofa_password_known"] = False
                acc["twofa_managed"] = False
                return "current_password_required"
            await client.edit_2fa(
                current_password=current_password,
                new_password=target_password,
                hint=target_password
            )
        else:
            await client.edit_2fa(new_password=target_password, hint=target_password)

        acc["twoFA"] = target_password
        acc["twofa_status"] = "enabled"
        acc["is_2fa_set"] = True
        acc["twofa_password_known"] = True
        acc["twofa_managed"] = True
        acc["twofa_managed_verified"] = True
        acc["twofa_managed_verified_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        acc["twofa_checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        return "configured"

    async def _safe_setup_2fa(self, acc):
        if not self.config_data.get("safe_mode_auto_2fa", True):
            return
        days_required = self.lifecycle_plan(acc)["twofa_days"]
        if acc.get("twofa_managed") or self.account_age_days(acc) < days_required:
            return

        preview_key = f"2fa:{acc.get('session')}"
        if self.config_data.get("test_mode", False):
            if preview_key not in self._test_previewed_sessions:
                self._test_previewed_sessions.add(preview_key)
                self.log(f"🧪 [{acc.get('phone')}] Тест: установка 2FA не выполнена.")
                self.audit_event("twofa_preview", acc, {})
            return

        allowed, reason = self.auth.can_run_outbound(acc)
        if not allowed:
            return
        try:
            async with self.auth.account_client(acc) as client:
                result = await self._apply_configured_twofa(client, acc)
            self.update_account_lifecycle(acc)
            self.save_account_entry(acc)
            if result == "current_password_required":
                self.audit_event("twofa_current_password_required", acc, {})
                self.log(
                    f"🔑 [{acc.get('phone')}] 2FA включена, но текущий пароль неизвестен. "
                    "Автоматическая замена ожидает пароль."
                )
                return
            if result == "already_configured":
                self.audit_event("twofa_target_already_set", acc, {})
                self.log(f"🔒 [{acc.get('phone')}] Нужный пароль 2FA уже установлен.")
                return
            self.audit_event("twofa_set", acc, {})
            self.log(f"🔒 [{acc.get('phone')}] 2FA установлен автоматически.")
        except TWOFA_PASSWORD_ERRORS:
            acc["twoFA"] = ""
            acc["twofa_password_known"] = False
            acc["twofa_managed"] = False
            acc["twofa_managed_verified"] = False
            self.update_account_lifecycle(acc)
            self.save_account_entry(acc)
            self.audit_event("twofa_current_password_invalid", acc, {})
            self.log(f"🔑 [{acc.get('phone')}] Сохранённый текущий пароль 2FA не подошёл; требуется актуальный пароль.")
        except Exception as exc:
            self.auth.save_error_status(acc, exc)
            self.log(f"⚠️ [{acc.get('phone')}] Ошибка автоматической установки 2FA: {exc}")

    def _contact_start_days(self):
        try:
            return max(0, int(self.config_data.get("contact_queue_start_days", 6) or 0))
        except (TypeError, ValueError):
            return 6

    def _contact_target_country(self, target):
        phone = normalise_contact_phone_target(target)
        if not phone:
            return ""
        country = str(detect_country_by_phone(phone) or "").strip()
        return "" if country == "🌐 Другое" else country

    def _contact_account_country(self, acc):
        phone = str(acc.get("phone", "") or "").strip()
        detected = str(detect_country_by_phone(phone) or "").strip() if phone else ""
        if detected and detected != "🌐 Другое":
            return detected
        country = str(acc.get("country", "") or "").strip()
        return "" if country == "🌐 Другое" else country

    def _contact_target_allowed_for_account(self, acc, target):
        """Route explicit phone-number targets only to accounts of the same GEO.

        Username/Telegram-ID targets do not carry reliable country metadata and
        therefore are not pre-routed by GEO.  A second check is performed after
        Telegram resolves the target if a phone number is visible there.
        """
        if not self.config_data.get("contact_queue_match_geo", True):
            return True
        target_country = self._contact_target_country(target)
        if not target_country:
            return True
        return self._contact_account_country(acc) == target_country

    def _contact_lifecycle_ready(self, acc, now=None):
        """Contacts become eligible after their age threshold and completed 2FA."""
        current = now or datetime.now()
        due_at = real_threshold_datetime(
            self.account_age_anchor_epoch(acc), self._contact_start_days()
        )
        if current < due_at:
            return False, due_at, "возраст аккаунта"
        plan = self.lifecycle_plan(acc)
        if (
            self.config_data.get("contact_queue_require_2fa", True)
            and plan["twofa_enabled"]
            and not acc.get("twofa_managed")
        ):
            return False, None, "ожидается 2FA"
        return True, due_at, "готово"

    def _autopilot_window_text(self):
        return (
            f"{self.config_data.get('autopilot_window_start', '12:00')}–"
            f"{self.config_data.get('autopilot_window_end', '20:00')}"
        )

    @staticmethod
    def _format_schedule_datetime(value):
        if not value:
            return "—"
        try:
            dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return "—"
        today = datetime.now().date()
        if dt.date() == today:
            return dt.strftime("сегодня %H:%M")
        if dt.date() == today + timedelta(days=1):
            return dt.strftime("завтра %H:%M")
        return dt.strftime("%d.%m %H:%M")

    def _lifecycle_task_spec(self, acc):
        """Return the next scheduled lifecycle task and the earliest legal time."""
        self.update_account_lifecycle(acc)
        stage = str(acc.get("lifecycle_stage", ""))
        if stage in {"paused", "review", "twofa_password_required"}:
            return None
        plan = self.lifecycle_plan(acc)
        if plan["profile_enabled"] and not acc.get("is_packaged"):
            not_before = real_threshold_datetime(self.account_age_anchor_epoch(acc), plan["profile_days"])
            token = (
                f"profile:{self.account_age_anchor_epoch(acc):.3f}:{plan['profile_days']}:"
                f"{int(bool(self.config_data.get('profile_overwrite_existing_name', False)))}:"
                f"{int(bool(self.config_data.get('profile_overwrite_existing_bio', False)))}:"
                f"{int(bool(self.config_data.get('profile_overwrite_existing_avatar', False)))}"
            )
            return {
                "kind": "profile_setup",
                "label": "Оформление профиля",
                "not_before": not_before,
                "plan_token": token,
            }

        if plan["twofa_enabled"] and not acc.get("twofa_managed"):
            not_before = real_threshold_datetime(self.account_age_anchor_epoch(acc), plan["twofa_days"])
            token = f"twofa:{self.account_age_anchor_epoch(acc):.3f}:{plan['twofa_days']}"
            return {
                "kind": "twofa",
                "label": "Проверка / установка 2FA",
                "not_before": not_before,
                "plan_token": token,
            }
        return None

    def _session_guard_delay_days(self):
        try:
            return max(0.0, float(self.config_data.get("session_guard_delay_days", 3)))
        except (TypeError, ValueError):
            return 3.0

    def _session_guard_interval_hours(self):
        try:
            return max(0.0, float(self.config_data.get("session_guard_check_interval_hours", 12)))
        except (TypeError, ValueError):
            return 12.0

    def _session_guard_protected_interval_minutes(self):
        try:
            return max(0.0, float(self.config_data.get("session_guard_protected_check_interval_minutes", 15)))
        except (TypeError, ValueError):
            return 15.0

    def _session_guard_task_spec(self, acc, now=None):
        if not self.config_data.get("session_guard_enabled", True):
            return None
        if "Валид" not in str(acc.get("status", "")):
            return None
        if str(acc.get("folder", "active")) != "active":
            return None
        if str(acc.get("operator_state", "active")) not in {"active", "other"}:
            return None
        current = now or datetime.now()
        delay_days = self._session_guard_delay_days()
        interval_hours = self._session_guard_interval_hours()
        protected_interval_minutes = self._session_guard_protected_interval_minutes()
        try:
            enrolled = float(acc.get("session_guard_enrolled_epoch", 0) or 0)
        except (TypeError, ValueError):
            enrolled = 0.0
        try:
            last_check = float(acc.get("session_guard_last_check_epoch", 0) or 0)
        except (TypeError, ValueError):
            last_check = 0.0
        baseline = list(acc.get("session_guard_baseline_ids", []) or [])
        if enrolled <= 0 or not acc.get("session_guard_baseline_captured", False):
            not_before = current
            phase = "enroll"
        else:
            maturity = datetime.fromtimestamp(enrolled) + timedelta(days=delay_days)
            if current < maturity and str(acc.get("session_guard_status", "watching")) != "risk":
                base = datetime.fromtimestamp(last_check) if last_check > 0 else current
                periodic = base + timedelta(hours=interval_hours)
                not_before = min(maturity, periodic)
                phase = "watch"
            else:
                base = datetime.fromtimestamp(last_check) if last_check > 0 else current
                not_before = base + timedelta(minutes=protected_interval_minutes)
                phase = "monitor"
        return {
            "kind": "session_guard",
            "label": "🛡 Session Guard: проверка авторизаций",
            "not_before": not_before,
            "plan_token": (
                f"session-guard:{phase}:days={delay_days:g}:interval={interval_hours:g}:protected={protected_interval_minutes:g}:"
                f"enrolled={enrolled:.3f}:last={last_check:.3f}:baseline={len(baseline)}:"
                f"status={acc.get('session_guard_status', 'new')}"
            ),
        }

    @staticmethod
    def _session_guard_display(account):
        status = str(account.get("session_guard_status", "new") or "new")
        other_count = int(account.get("session_guard_other_count", 0) or 0)
        new_count = int(account.get("session_guard_new_count", 0) or 0)
        if status == "risk":
            return f"🔴 риск · других {other_count} · новых {new_count}"
        if status == "protected":
            return "🟢 защищён · других сессий нет"
        if status == "watching":
            return f"🟡 наблюдение · зафиксировано {other_count}"
        if status == "error":
            return "🟠 ошибка проверки"
        return "⚪ ожидает регистрации"

    def _session_guard_apply_pause(self, acc, risk, reason=""):
        owned = bool(acc.get("session_guard_pause_owned", False))
        current_reason = str(acc.get("outbound_pause_reason", "") or "")
        if risk and self.config_data.get("session_guard_pause_on_risk", True):
            if not current_reason or owned:
                acc["outbound_paused"] = True
                acc["outbound_pause_reason"] = "Session Guard: " + (reason or "обнаружены другие активные сессии")
                acc["session_guard_pause_owned"] = True
        elif not risk and owned and current_reason.startswith("Session Guard:"):
            acc["outbound_paused"] = False
            acc["outbound_pause_reason"] = ""
            acc["session_guard_pause_owned"] = False
            if str(acc.get("lifecycle_stage", "")) == "paused":
                self.update_account_lifecycle(acc)

    async def _safe_session_guard_scheduled(self, acc):
        if not self.config_data.get("session_guard_enabled", True):
            return {"result": "cancel", "error": "Session Guard выключен"}
        now_epoch = time.time()
        delay_days = self._session_guard_delay_days()
        try:
            async with self.auth.account_client(
                acc,
                cancel_check=lambda: self._safe_mode_stop_requested or self._closing,
            ) as client:
                response = await client(functions.account.GetAuthorizationsRequest())
            snapshot = build_authorization_snapshot(getattr(response, "authorizations", []) or [])
            if snapshot.get("current") is None:
                raise RuntimeError("Telegram не вернул текущую авторизацию")

            others = list(snapshot.get("others", []) or [])
            other_ids = [str(item.get("id", "")) for item in others if str(item.get("id", ""))]
            if not acc.get("session_guard_baseline_captured", False):
                acc["session_guard_baseline_ids"] = other_ids
                acc["session_guard_baseline_captured"] = True
                acc["session_guard_enrolled_epoch"] = now_epoch
                acc["session_guard_enrolled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                acc["session_guard_status"] = "watching"
                acc["session_guard_other_count"] = len(others)
                acc["session_guard_new_count"] = 0
                acc["session_guard_older_count"] = len(snapshot.get("older", []) or [])
                acc["session_guard_authorizations"] = others
                acc["session_guard_last_check_epoch"] = now_epoch
                acc["session_guard_last_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                acc["session_guard_risk_reason"] = ""
                self._session_guard_apply_pause(acc, False)
                self.save_account_entry(acc)
                self.audit_event(
                    "session_guard_enrolled", acc,
                    {"other_sessions": len(others), "delay_days": delay_days},
                )
                self.log(
                    f"🛡 [{acc.get('phone')}] Session Guard активирован: "
                    f"зафиксировано других сессий {len(others)}, контроль через {delay_days} дн."
                )
                return {"result": "success"}

            comparison = compare_with_baseline(snapshot, acc.get("session_guard_baseline_ids", []))
            try:
                enrolled = float(acc.get("session_guard_enrolled_epoch", now_epoch) or now_epoch)
            except (TypeError, ValueError):
                enrolled = now_epoch
            matured = now_epoch >= enrolled + delay_days * 86400
            new_count = len(comparison.get("new_ids", []) or [])
            risk = bool(new_count > 0 or (matured and comparison.get("other_count", 0) > 0))
            if new_count > 0:
                reason = f"после регистрации появилось новых сессий: {new_count}"
            elif matured and comparison.get("other_count", 0) > 0:
                reason = f"после {delay_days} дн. остались другие сессии: {comparison.get('other_count', 0)}"
            else:
                reason = ""

            acc["session_guard_status"] = "risk" if risk else ("protected" if matured else "watching")
            acc["session_guard_other_count"] = int(comparison.get("other_count", 0) or 0)
            acc["session_guard_new_count"] = new_count
            acc["session_guard_older_count"] = int(comparison.get("older_count", 0) or 0)
            acc["session_guard_authorizations"] = others
            acc["session_guard_last_check_epoch"] = now_epoch
            acc["session_guard_last_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            acc["session_guard_risk_reason"] = reason
            if not self.config_data.get("test_mode", False):
                self._session_guard_apply_pause(acc, risk, reason)
            self.save_account_entry(acc)
            self.audit_event(
                "session_guard_checked", acc,
                {
                    "status": acc["session_guard_status"],
                    "other_sessions": acc["session_guard_other_count"],
                    "new_sessions": new_count,
                    "older_sessions": acc["session_guard_older_count"],
                    "matured": matured,
                },
            )
            if risk:
                self.log(f"🔴 [{acc.get('phone')}] Session Guard: {reason}.")
                self._session_guard_maybe_prompt_cleanup()
            else:
                self.log(
                    f"🛡 [{acc.get('phone')}] Session Guard: {self._session_guard_display(acc)}."
                )
            return {"result": "success"}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            acc["session_guard_status"] = "error"
            acc["session_guard_last_error"] = str(exc)[:500]
            acc["session_guard_last_check_epoch"] = now_epoch
            acc["session_guard_last_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.save_account_entry(acc)
            self.log(f"⚠️ [{acc.get('phone')}] Session Guard: ошибка проверки: {exc}")
            return {
                "result": "retry",
                "retry_at": datetime.now() + timedelta(minutes=max(0.0, float(self.config_data.get("session_guard_error_retry_minutes", 30)))),
                "error": str(exc),
            }

    def _session_guard_maybe_prompt_cleanup(self):
        if not self.config_data.get("session_guard_auto_prompt", True):
            return False
        if self.config_data.get("test_mode", False) or self._closing:
            return False
        if getattr(self, "_session_guard_prompt_pending", False):
            return False

        risky = [
            acc for acc in self.config_data.get("accounts", [])
            if str(acc.get("session_guard_status", "")) == "risk"
            and "Валид" in str(acc.get("status", ""))
        ]
        if not risky:
            return False

        try:
            cooldown_hours = max(
                1.0,
                float(self.config_data.get("session_guard_auto_prompt_cooldown_hours", 6)),
            )
        except (TypeError, ValueError):
            cooldown_hours = 6.0
        now_epoch = time.time()
        last_prompt = float(getattr(self, "_session_guard_last_prompt_epoch", 0.0) or 0.0)
        if now_epoch - last_prompt < cooldown_hours * 3600:
            return False

        self._session_guard_prompt_pending = True
        self.after(0, self._session_guard_prompt_cleanup_ui)
        return True

    def _session_guard_prompt_cleanup_ui(self):
        self._session_guard_prompt_pending = False
        self._session_guard_last_prompt_epoch = time.time()

        risky = [
            acc for acc in self.config_data.get("accounts", [])
            if str(acc.get("session_guard_status", "")) == "risk"
            and "Валид" in str(acc.get("status", ""))
        ]
        if not risky or self._closing or self.config_data.get("test_mode", False):
            return False

        confirmed = messagebox.askyesno(
            "Session Guard — обнаружен риск",
            f"Session Guard обнаружил аккаунтов с риском: {len(risky)}.\n\n"
            "Можно обработать всю пачку одним действием. Telegram завершит остальные "
            "авторизации, а текущая сессия менеджера останется активной.\n\n"
            "Запустить массовую очистку сейчас?",
        )
        if confirmed:
            return self.cleanup_session_guard_risk_accounts(skip_confirmation=True)
        return False

    def cleanup_session_guard_risk_accounts(self, *, skip_confirmation=False):
        risky = [
            acc for acc in self.config_data.get("accounts", [])
            if str(acc.get("session_guard_status", "")) == "risk"
            and "Валид" in str(acc.get("status", ""))
        ]
        if not risky:
            return messagebox.showinfo("Session Guard", "Аккаунтов с риском сейчас нет.")
        if self.config_data.get("test_mode", False):
            return messagebox.showinfo("Session Guard", "В тестовом режиме завершение Telegram-сессий отключено.")
        if not skip_confirmation and not messagebox.askyesno(
            "Session Guard — массовая очистка",
            f"Аккаунтов с риском: {len(risky)}.\n\n"
            "Для каждого аккаунта Telegram завершит ВСЕ другие авторизации, кроме текущей сессии менеджера. "
            "Подтверждение действует сразу на всю пачку.\n\nПродолжить?",
        ):
            return False

        async def _task():
            semaphore = asyncio.Semaphore(self._account_parallel_limit())
            results = {"ok": 0, "failed": 0}

            async def clean_one(acc):
                async with semaphore:
                    try:
                        async with self.auth.account_client(acc) as client:
                            before = await client(functions.account.GetAuthorizationsRequest())
                            noncurrent = [
                                auth for auth in list(getattr(before, "authorizations", []) or [])
                                if not bool(getattr(auth, "current", False))
                            ]
                            if noncurrent:
                                await client(functions.auth.ResetAuthorizationsRequest())
                            after = await client(functions.account.GetAuthorizationsRequest())
                        snapshot = build_authorization_snapshot(getattr(after, "authorizations", []) or [])
                        remaining = len(snapshot.get("others", []) or [])
                        acc["session_guard_status"] = "protected" if remaining == 0 else "risk"
                        acc["session_guard_other_count"] = remaining
                        acc["session_guard_new_count"] = 0
                        acc["session_guard_older_count"] = len(snapshot.get("older", []) or [])
                        acc["session_guard_authorizations"] = list(snapshot.get("others", []) or [])
                        acc["session_guard_last_check_epoch"] = time.time()
                        acc["session_guard_last_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        acc["session_guard_risk_reason"] = "" if remaining == 0 else f"осталось других сессий: {remaining}"
                        if remaining == 0:
                            acc["session_guard_baseline_ids"] = []
                            self._session_guard_apply_pause(acc, False)
                            results["ok"] += 1
                        else:
                            results["failed"] += 1
                        self.save_account_entry(acc)
                        self.audit_event(
                            "session_guard_cleanup", acc,
                            {"before_other": len(noncurrent), "remaining_other": remaining},
                        )
                        self.log(
                            f"🛡 [{acc.get('phone')}] Session Guard очистка: "
                            f"было других {len(noncurrent)}, осталось {remaining}."
                        )
                    except Exception as exc:
                        results["failed"] += 1
                        self.log(f"❌ [{acc.get('phone')}] Session Guard очистка: {exc}")

            await asyncio.gather(*(clean_one(acc) for acc in risky))
            if self._safe_mode_running:
                self._sync_autopilot_schedule()
            self.after(
                0,
                lambda: messagebox.showinfo(
                    "Session Guard",
                    f"Массовая очистка завершена.\nУспешно: {results['ok']}\nОшибок/остатков: {results['failed']}",
                ),
            )

        bg_worker.submit(_task())
        return True

    def _health_task_spec(self):
        if not self.config_data.get("health_check_enabled", True):
            return None
        try:
            interval_hours = max(0.01, float(self.config_data.get("health_check_interval_hours", 12) or 12))
        except (TypeError, ValueError):
            interval_hours = 12.0
        last_text = str(self.config_data.get("last_health_check_at", "") or "").strip()
        try:
            last = datetime.strptime(last_text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            last = datetime.now()
        not_before = last + timedelta(hours=interval_hours)
        return {
            "kind": "health_check",
            "label": "Проверка авторизации и состояния базы",
            "not_before": not_before,
            "plan_token": f"health:{interval_hours:g}:{last.strftime('%Y-%m-%d %H:%M:%S')}",
        }

    def _sync_contact_queue_accounts(self, force=False):
        if not force and not self.config_data.get("contact_queue_autorun_enabled", False):
            return
        active_accounts = [
            acc for acc in self.config_data.get("accounts", [])
            if "Валид" in str(acc.get("status", ""))
            and str(acc.get("folder", "active")) == "active"
            and str(acc.get("operator_state", "active")) == "active"
        ]
        account_ids = [contact_queue_account_id(acc) for acc in active_accounts]
        account_ids = [account_id for account_id in account_ids if account_id]
        started = {
            contact_queue_account_id(acc): acc.get("age_started_epoch") or acc.get("added_at") or acc.get("created_at")
            for acc in active_accounts if contact_queue_account_id(acc)
        }
        signature = (
            bool(self.config_data.get("contact_queue_match_geo", True)),
            tuple((
                contact_queue_account_id(acc),
                str(started.get(contact_queue_account_id(acc), "")),
                self._contact_account_country(acc),
            ) for acc in active_accounts if contact_queue_account_id(acc)),
        )
        if not force and signature == self._contact_queue_sync_signature:
            return
        self.contact_queue.register_accounts(account_ids, started)
        account_map = {
            contact_queue_account_id(acc): acc
            for acc in active_accounts if contact_queue_account_id(acc)
        }
        self.contact_queue.replace_targets(account_ids)
        self.contact_queue.sync_targets_to_accounts(
            account_ids,
            allowed=lambda account_id, target: (
                str(account_id) != str(target)
                and str(target) in account_map
                and self._contact_target_allowed_for_account(account_map.get(str(account_id), {}), str(target))
                and self._contact_target_allowed_for_account(account_map.get(str(target), {}), str(account_id))
            ),
            prune_disallowed=True,
        )
        self._contact_queue_sync_signature = signature
        self.config_data["contact_queue_mode"] = "mutual_managed"
        self.config_data["contact_queue_targets"] = []

    def _group_join_account_id(self, acc):
        return scheduler_account_id(acc)

    def _sync_group_join_accounts(self):
        accounts = [
            acc for acc in self.config_data.get("accounts", [])
            if self._group_join_account_id(acc)
            and "Валид" in str(acc.get("status", ""))
            and str(acc.get("folder", "active")) == "active"
            and str(acc.get("operator_state", "active")) == "active"
        ]
        ids = [self._group_join_account_id(acc) for acc in accounts]
        started = {
            self._group_join_account_id(acc): acc.get("age_started_epoch") or acc.get("added_at") or acc.get("created_at")
            for acc in accounts if self._group_join_account_id(acc)
        }
        targets = tuple(str(item).strip() for item in self.config_data.get("group_join_targets", []) if str(item).strip())
        signature = (tuple((aid, str(started.get(aid, ""))) for aid in ids), targets)
        if signature == self._group_join_sync_signature:
            return
        self.group_join_queue.set_active_accounts(ids, started)
        self.group_join_queue.replace_targets(targets)
        self._group_join_sync_signature = signature

    def _group_join_eligible(self, acc):
        if not self.config_data.get("group_join_enabled", False):
            return False
        if not acc or "Валид" not in str(acc.get("status", "")):
            return False
        if str(acc.get("folder", "active")) != "active":
            return False
        if str(acc.get("operator_state", "active")) != "active":
            return False
        if str(acc.get("lifecycle_stage", "")) != "ready":
            return False
        if acc.get("outbound_paused") or acc.get("outbound_pause_reason"):
            return False
        if self.config_data.get("safe_adaptation_enabled", True) and acc.get("adaptation_status") != "complete":
            return False
        try:
            start_days = max(0.0, float(self.config_data.get("group_join_start_days", 7)))
        except (TypeError, ValueError):
            start_days = 7.0
        if real_elapsed_seconds(self.account_age_anchor_epoch(acc)) < start_days * 86400:
            return False
        aid = self._group_join_account_id(acc)
        if not aid or self.group_join_queue.account_disabled_reason(aid):
            return False
        return True

    def _group_join_task_spec(self, acc, now=None):
        if not self._group_join_eligible(acc):
            return None
        current = now or datetime.now()
        aid = self._group_join_account_id(acc)
        assignment = self.group_join_queue.ensure_assignment(aid, current)
        if assignment is None:
            return None
        eligible = self.group_join_queue.account_next_eligible_at(aid, current)
        retry_at = float(assignment.get("retry_at", 0) or 0)
        if retry_at > 0:
            eligible = max(eligible, datetime.fromtimestamp(retry_at))
        display = str(assignment.get("display") or assignment.get("target_key") or "группа")
        return {
            "kind": "group_join",
            "label": f"👥 Вступление: {display}",
            "not_before": eligible,
            "metadata": {
                "group_target_key": str(assignment.get("target_key", "")),
                "group_kind": str(assignment.get("kind", "")),
                "group_value": str(assignment.get("value", "")),
                "group_display": display,
            },
            "plan_token": (
                f"group-join:{assignment.get('target_key')}:{assignment.get('status')}:"
                f"retry={retry_at:.3f}:eligible={eligible.isoformat(timespec='seconds')}"
            ),
        }

    async def _group_join_wait_global_slot(self):
        delay = max(0.0, float(self.config_data.get("group_join_global_delay_seconds", 0)))
        if delay <= 0:
            return None
        if self._group_join_global_lock is None:
            self._group_join_global_lock = asyncio.Lock()
        await self._group_join_global_lock.acquire()
        try:
            remaining = max(0.0, self.group_join_queue.global_ready_at() - time.time())
            if remaining > 0:
                await asyncio.sleep(remaining)
            return self._group_join_global_lock
        except Exception:
            self._group_join_global_lock.release()
            raise

    async def _safe_group_join_scheduled(self, acc, task):
        if not self.config_data.get("group_join_enabled", False):
            return {"result": "cancel", "error": "Вступление в группы выключено"}
        aid = self._group_join_account_id(acc)
        target_key = str(task.metadata.get("group_target_key") or "")
        kind = str(task.metadata.get("group_kind") or "")
        value = str(task.metadata.get("group_value") or "")
        display = str(task.metadata.get("group_display") or target_key)
        assignment = self.group_join_queue.assignment_for_account(aid)
        if assignment is None or str(assignment.get("target_key")) != target_key:
            return {"result": "success"}
        if self.config_data.get("test_mode", False):
            self.group_join_queue.record_preview(aid, target_key)
            self.log(f"🧪 [{acc.get('phone')}] Тест: вступление в {display} не отправлено в Telegram.")
            self.audit_event("group_join_preview", acc, {"group": display})
            return {"result": "preview"}
        allowed, reason = self.auth.can_run_outbound(acc)
        if not allowed:
            retry_seconds = max(0.0, float(self.config_data.get("group_join_error_retry_seconds", 1800)))
            self.group_join_queue.record_retry(aid, target_key, reason, retry_seconds=retry_seconds)
            return {"result": "not_due", "not_before": datetime.now() + timedelta(seconds=retry_seconds), "error": reason}

        global_lock = None
        try:
            global_lock = await self._group_join_wait_global_slot()
            self.group_join_queue.mark_attempt(aid, target_key)
            async with self.auth.account_client(
                acc,
                cancel_check=lambda: self._safe_mode_stop_requested or self._closing,
            ) as client:
                if kind == "public":
                    entity = await client.get_entity(value)
                    telegram_id = str(getattr(entity, "id", "") or "")
                    try:
                        await client(functions.channels.JoinChannelRequest(channel=entity))
                        joined_now = True
                    except tg_errors.UserAlreadyParticipantError:
                        joined_now = False
                    except tg_errors.InviteRequestSentError:
                        self.group_join_queue.record_waiting_approval(aid, target_key)
                        self.log(f"🕓 [{acc.get('phone')}] Заявка на вступление отправлена: {display}")
                        self.audit_event("group_join_waiting_approval", acc, {"group": display})
                        return {"result": "success"}
                elif kind == "invite":
                    telegram_id = ""
                    try:
                        updates = await client(functions.messages.ImportChatInviteRequest(hash=value))
                        chats = list(getattr(updates, "chats", []) or [])
                        if chats:
                            telegram_id = str(getattr(chats[0], "id", "") or "")
                        joined_now = True
                    except tg_errors.UserAlreadyParticipantError:
                        joined_now = False
                    except tg_errors.InviteRequestSentError:
                        self.group_join_queue.record_waiting_approval(aid, target_key)
                        self.log(f"🕓 [{acc.get('phone')}] Заявка на вступление отправлена: {display}")
                        self.audit_event("group_join_waiting_approval", acc, {"group": display})
                        return {"result": "success"}
                else:
                    self.group_join_queue.record_permanent_failure(aid, target_key, "Неизвестный тип ссылки", disable_target=True)
                    return {"result": "success"}

            self.group_join_queue.record_joined(aid, target_key, already=not joined_now, telegram_id=telegram_id)
            if joined_now:
                self.log(f"✅ [{acc.get('phone')}] Вступил в группу: {display}")
                self.audit_event("group_joined", acc, {"group": display, "telegram_id": telegram_id})
            else:
                self.log(f"ℹ️ [{acc.get('phone')}] Уже состоит в группе: {display}")
                self.audit_event("group_already_joined", acc, {"group": display, "telegram_id": telegram_id})
            return {"result": "success"}
        except tg_errors.FloodWaitError as exc:
            seconds = max(0.0, float(getattr(exc, "seconds", 0) or 0))
            extra = max(0.0, float(self.config_data.get("group_join_floodwait_extra_seconds", 0)))
            total = seconds + extra
            self.group_join_queue.record_retry(aid, target_key, f"FloodWait {seconds:g} сек", retry_seconds=total)
            self.log(f"⏸ [{acc.get('phone')}] Вступление в группы: FloodWait {seconds:g} сек" + (f" + {extra:g} сек" if extra else ""))
            return {"result": "not_due", "not_before": datetime.now() + timedelta(seconds=total), "error": str(exc)}
        except tg_errors.ChannelsTooMuchError:
            reason = "Достигнут лимит групп/каналов Telegram для аккаунта"
            self.group_join_queue.disable_account(aid, reason)
            self.group_join_queue.record_retry(aid, target_key, reason, retry_seconds=0)
            self.log(f"🛑 [{acc.get('phone')}] {reason}. Этап групп для аккаунта остановлен.")
            return {"result": "success"}
        except tg_errors.UserBannedInChannelError:
            self.group_join_queue.record_permanent_failure(aid, target_key, "Аккаунт заблокирован в этой группе")
            self.log(f"🚫 [{acc.get('phone')}] Заблокирован в группе: {display}")
            return {"result": "success"}
        except (tg_errors.ChannelPrivateError, tg_errors.InviteHashExpiredError, tg_errors.InviteHashInvalidError) as exc:
            self.group_join_queue.record_permanent_failure(aid, target_key, str(exc), disable_target=True)
            self.log(f"🚫 Группа/ссылка недоступна: {display}: {exc}")
            return {"result": "success"}
        except (ValueError, TypeError) as exc:
            self.group_join_queue.record_permanent_failure(aid, target_key, str(exc), disable_target=True)
            self.log(f"🚫 Некорректная ссылка группы: {display}: {exc}")
            return {"result": "success"}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Session/authorization errors are still routed through the main account status handler.
            try:
                self.auth.save_error_status(acc, exc)
            except Exception:
                pass
            retry_seconds = max(0.0, float(self.config_data.get("group_join_error_retry_seconds", 1800)))
            self.group_join_queue.record_retry(aid, target_key, str(exc), retry_seconds=retry_seconds)
            self.log(f"⚠️ [{acc.get('phone')}] Ошибка вступления в {display}: {exc}")
            return {"result": "not_due", "not_before": datetime.now() + timedelta(seconds=retry_seconds), "error": str(exc)}
        finally:
            if global_lock is not None:
                # Start the user-configured cross-account pause from the actual Telegram request window.
                self.group_join_queue.mark_global_request()
                global_lock.release()

    def _group_discover_queries(self):
        raw = self.config_data.get("group_join_discover_queries", [])
        if isinstance(raw, str):
            candidates = re.split(r"[,\n;]+", raw)
        elif isinstance(raw, (list, tuple)):
            candidates = [str(item) for item in raw]
        else:
            candidates = []
        queries = []
        for candidate in candidates:
            text = str(candidate or "").strip()
            if text and text not in queries:
                queries.append(text)
        return queries[:20]

    def _group_discover_bound(self, key):
        try:
            return max(0, int(float(self.config_data.get(key, 0) or 0)))
        except (TypeError, ValueError):
            return 0

    def _group_discover_cooldown_seconds(self):
        try:
            minutes = int(float(self.config_data.get("group_join_discover_cooldown_minutes", 360) or 0))
        except (TypeError, ValueError):
            minutes = 360
        return max(60, minutes) * 60.0

    @staticmethod
    def _pick_discoverable_group(entities, known_keys, min_members=0, max_members=0):
        """Pick one suitable public supergroup from a Telegram search result.

        Pure attribute filtering, no I/O, so it is testable without Telegram.
        """
        known = {str(key) for key in (known_keys or set())}
        for entity in entities or []:
            username = str(getattr(entity, "username", "") or "").strip()
            if not username:
                continue
            if not bool(getattr(entity, "megagroup", False)):
                continue
            if bool(getattr(entity, "broadcast", False)):
                continue
            if bool(getattr(entity, "scam", False)) or bool(getattr(entity, "fake", False)):
                continue
            if bool(getattr(entity, "restricted", False)):
                continue
            # Search may return groups we already belong to; left is False means participant.
            if getattr(entity, "left", None) is False:
                continue
            item = normalize_group_target("@" + username)
            if item is None or item["key"] in known:
                continue
            try:
                size = int(getattr(entity, "participants_count", 0) or 0)
            except (TypeError, ValueError):
                size = 0
            if min_members > 0 and size < min_members:
                continue
            if max_members > 0 and size > max_members:
                continue
            return item
        return None

    def _group_discover_task_spec(self, acc, now=None):
        if not self.config_data.get("group_join_discover_enabled", False):
            return None
        if not self.config_data.get("group_join_enabled", False):
            return None
        if not self._group_join_eligible(acc):
            return None
        aid = self._group_join_account_id(acc)
        if not aid:
            return None
        current = now or datetime.now()
        # Manual targets always win: search only while this account has no join assigned.
        if self.group_join_queue.assignment_for_account(aid) is not None:
            return None
        if self.group_join_queue.daily_remaining(aid, current) <= 0:
            return None
        remaining_attempts = self.group_join_queue.attempts_remaining(aid, current)
        if remaining_attempts is not None and remaining_attempts <= 0:
            return None
        if not self._group_discover_queries():
            return None
        last_epoch = float(acc.get("group_discover_last_epoch", 0) or 0)
        next_epoch = float(acc.get("group_discover_next_epoch", 0) or 0)
        not_before = datetime.fromtimestamp(max(current.timestamp(), next_epoch))
        return {
            "kind": "group_discover",
            "label": "🔎 Поиск новых групп",
            "not_before": not_before,
            "metadata": {},
            "plan_token": f"group-discover:{last_epoch:.0f}",
        }

    async def _safe_group_discover_scheduled(self, acc, task):
        if not self.config_data.get("group_join_discover_enabled", False):
            return {"result": "cancel", "error": "Самостоятельный поиск групп выключен"}
        aid = self._group_join_account_id(acc)
        queries = self._group_discover_queries()
        if not aid or not queries:
            return {"result": "success"}
        allowed, reason = self.auth.can_run_outbound(acc)
        if not allowed:
            return {
                "result": "not_due",
                "not_before": datetime.now() + timedelta(minutes=15),
                "error": reason,
            }
        query = random.choice(queries)
        min_members = self._group_discover_bound("group_join_discover_min_members")
        max_members = self._group_discover_bound("group_join_discover_max_members")
        started = time.time()
        try:
            async with self.auth.account_client(
                acc,
                cancel_check=lambda: self._safe_mode_stop_requested or self._closing,
            ) as client:
                found = await client(functions.contacts.SearchRequest(q=query, limit=50))
            known = set(self.group_join_queue.target_pool())
            known.update(self.group_join_queue.state.get("disabled_targets", {}))
            chosen = self._pick_discoverable_group(
                list(getattr(found, "chats", []) or []), known, min_members, max_members
            )
            acc["group_discover_last_epoch"] = started
            acc["group_discover_last_query"] = query
            acc["group_discover_next_epoch"] = started + self._group_discover_cooldown_seconds()
            if chosen is None:
                self.log(f"🔎 [{acc.get('phone')}] Поиск групп «{query}»: новых подходящих нет.")
                self.audit_event("group_discover_empty", acc, {"query": query})
                self.save_account_entry(acc, refresh=False)
                return {"result": "success"}
            key = self.group_join_queue.add_discovered_target(chosen["display"], {"query": query})
            if not key:
                self.log(f"🔎 [{acc.get('phone')}] Пул найденных групп заполнен: {chosen['display']}")
                self.save_account_entry(acc, refresh=False)
                return {"result": "success"}
            self.log(f"🔎 [{acc.get('phone')}] Найдена группа по теме «{query}»: {chosen['display']}")
            self.audit_event("group_discovered", acc, {"query": query, "group": chosen["display"]})
            self.save_account_entry(acc, refresh=False)
            return {"result": "success"}
        except tg_errors.FloodWaitError as exc:
            seconds = max(0.0, float(getattr(exc, "seconds", 0) or 0))
            extra = max(0.0, float(self.config_data.get("group_join_floodwait_extra_seconds", 0)))
            total = max(60.0, seconds + extra)
            acc["group_discover_next_epoch"] = time.time() + total
            self.save_account_entry(acc, refresh=False)
            self.log(f"⏸ [{acc.get('phone')}] Поиск групп: FloodWait {seconds:g} сек")
            return {"result": "not_due", "not_before": datetime.now() + timedelta(seconds=total), "error": str(exc)}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            try:
                self.auth.save_error_status(acc, exc)
            except Exception:
                pass
            retry_seconds = 1800.0
            acc["group_discover_next_epoch"] = time.time() + retry_seconds
            self.log(f"⚠️ [{acc.get('phone')}] Ошибка поиска групп «{query}»: {exc}")
            return {
                "result": "not_due",
                "not_before": datetime.now() + timedelta(seconds=retry_seconds),
                "error": str(exc),
            }

    def _group_read_eligible(self, acc):
        if not self.config_data.get("group_read_enabled", False):
            return False
        if not acc or "Валид" not in str(acc.get("status", "")):
            return False
        if str(acc.get("folder", "active")) != "active":
            return False
        if str(acc.get("operator_state", "active")) != "active":
            return False
        if str(acc.get("lifecycle_stage", "")) != "ready":
            return False
        if acc.get("outbound_paused") or acc.get("outbound_pause_reason"):
            return False
        if self.config_data.get("safe_adaptation_enabled", True) and acc.get("adaptation_status") != "complete":
            return False
        aid = self._group_join_account_id(acc)
        return bool(aid and self.group_join_queue.membership_targets_for_account(aid))

    def _group_read_task_spec(self, acc, now=None):
        if not self._group_read_eligible(acc):
            return None
        current = now or datetime.now()
        aid = self._group_join_account_id(acc)
        preview = bool(self.config_data.get("test_mode", False))
        target = self.group_join_queue.select_read_target(
            aid,
            daily_min=int(self.config_data.get("group_read_daily_min", 1)),
            daily_max=int(self.config_data.get("group_read_daily_max", 3)),
            first_delay_seconds=float(self.config_data.get("group_read_first_delay_seconds", 300)),
            now=current,
            preview=preview,
        )
        if target is None:
            return None
        not_before = datetime.fromtimestamp(float(target.get("not_before", current.timestamp()) or current.timestamp()))
        display = str(target.get("display") or target.get("target_key") or "группа")
        last_at = float(target.get("read_preview_last_at" if preview else "read_last_at", 0) or 0)
        return {
            "kind": "group_read",
            "label": f"👀 Пассивное чтение: {display}",
            "not_before": not_before,
            "metadata": {
                "group_target_key": str(target.get("target_key", "")),
                "group_kind": str(target.get("kind", "")),
                "group_value": str(target.get("value", "")),
                "group_display": display,
                "group_telegram_id": str(target.get("telegram_id", "")),
            },
            "plan_token": (
                f"group-read:{target.get('target_key')}:last={last_at:.3f}:"
                f"due={not_before.isoformat(timespec='seconds')}:preview={int(preview)}"
            ),
        }

    async def _group_read_wait_global_slot(self):
        delay = max(0.0, float(self.config_data.get("group_read_global_delay_seconds", 0)))
        if delay <= 0:
            return None
        if self._group_read_global_lock is None:
            self._group_read_global_lock = asyncio.Lock()
        await self._group_read_global_lock.acquire()
        try:
            remaining = max(0.0, self.group_join_queue.read_global_ready_at() - time.time())
            if remaining > 0:
                await asyncio.sleep(remaining)
            return self._group_read_global_lock
        except Exception:
            self._group_read_global_lock.release()
            raise

    async def _resolve_group_read_entity(self, client, kind, value, telegram_id=""):
        if kind == "public":
            return await client.get_entity(value)
        if kind == "invite":
            # CheckChatInvite is read-only. If this Session is already a member,
            # Telegram returns ChatInviteAlready and exposes the chat entity.
            try:
                checked = await client(functions.messages.CheckChatInviteRequest(hash=value))
                chat = getattr(checked, "chat", None)
                if chat is not None:
                    return chat
            except (tg_errors.InviteHashExpiredError, tg_errors.InviteHashInvalidError):
                raise
            except Exception:
                pass
            if str(telegram_id or "").isdigit():
                try:
                    return await client.get_entity(int(telegram_id))
                except Exception:
                    target_id = int(telegram_id)
                    async for dialog in client.iter_dialogs():
                        entity = getattr(dialog, "entity", None)
                        if int(getattr(entity, "id", 0) or 0) == target_id:
                            return entity
            raise RuntimeError("Не удалось определить приватную группу для пассивного чтения")
        raise RuntimeError("Неизвестный тип группы")

    @staticmethod
    def _group_read_peer_key(peer):
        """Stable key shared by InputPeer* and Peer* objects."""
        for attr in ("channel_id", "chat_id", "user_id"):
            value = getattr(peer, attr, None)
            if value is not None:
                try:
                    return attr, int(value)
                except (TypeError, ValueError):
                    pass
        return "", 0

    def _group_read_due_memberships(self, memberships, now_epoch=None):
        """Group-specific due checks; account-level cooldown is already handled by the scheduled task."""
        current = float(time.time() if now_epoch is None else now_epoch)
        first_delay = max(0.0, float(self.config_data.get("group_read_first_delay_seconds", 300)))
        result = []
        for item in memberships:
            last_at = float(item.get("read_last_at", 0) or 0)
            if last_at <= 0:
                first_due = float(item.get("joined_at", 0) or 0) + first_delay
                if first_due > current:
                    continue
            retry_due = float(item.get("read_retry_at", 0) or 0)
            if retry_due > current:
                continue
            no_new_due = float(item.get("read_no_new_until", 0) or 0)
            if no_new_due > current:
                continue
            result.append(item)
        return result

    async def _group_read_choose_target(self, client, memberships, fallback_target_key):
        """Prefer live unread chats, otherwise preserve the queue's normal rotation choice."""
        fallback = next(
            (item for item in memberships if str(item.get("target_key")) == str(fallback_target_key)),
            memberships[0] if memberships else None,
        )
        if fallback is None or not bool(self.config_data.get("group_read_prioritize_unread", True)):
            return fallback, None, None, False, 0

        candidates = self._group_read_due_memberships(memberships)
        if not candidates:
            return fallback, None, None, False, 0

        resolved = []
        for item in candidates:
            try:
                entity = await self._resolve_group_read_entity(
                    client,
                    str(item.get("kind", "")),
                    str(item.get("value", "")),
                    str(item.get("telegram_id", "")),
                )
                input_peer = await client.get_input_entity(entity)
                peer_key = self._group_read_peer_key(input_peer)
                if peer_key[1]:
                    resolved.append({
                        "item": item,
                        "entity": entity,
                        "input_peer": input_peer,
                        "peer_key": peer_key,
                    })
            except Exception:
                # One stale/unavailable group must not prevent the other memberships
                # from being checked for unread messages.
                continue

        if not resolved:
            return fallback, None, None, False, 0

        dialog_map = {}
        # Keep requests bounded even for accounts that belong to many groups.
        for offset in range(0, len(resolved), 50):
            chunk = resolved[offset:offset + 50]
            try:
                result = await client(
                    functions.messages.GetPeerDialogsRequest(
                        peers=[types.InputDialogPeer(row["input_peer"]) for row in chunk]
                    )
                )
                for dialog in list(getattr(result, "dialogs", []) or []):
                    key = self._group_read_peer_key(getattr(dialog, "peer", None))
                    if key[1]:
                        dialog_map[key] = dialog
            except Exception:
                # Fallback to exact per-chat lookups for this small chunk.
                for row in chunk:
                    try:
                        dialog_map[row["peer_key"]] = await self._group_read_load_dialog(
                            client, row["entity"]
                        )
                    except Exception:
                        continue

        unread_rows = []
        fallback_row = None
        for row in resolved:
            dialog = dialog_map.get(row["peer_key"])
            if str(row["item"].get("target_key")) == str(fallback_target_key):
                fallback_row = (row, dialog)
            if dialog is None:
                continue
            unread_count = max(0, int(getattr(dialog, "unread_count", 0) or 0))
            if unread_count <= 0:
                continue
            last_at = float(row["item"].get("read_last_at", 0) or 0)
            unread_rows.append(
                (last_at, str(row["item"].get("target_key", "")), row, dialog, unread_count)
            )

        if unread_rows:
            # Unread wins first; inside that set keep the old "least recently viewed" rotation.
            unread_rows.sort(key=lambda value: (value[0], value[1]))
            _last, _key, row, dialog, unread_count = unread_rows[0]
            return row["item"], row["entity"], dialog, True, unread_count

        if fallback_row is not None:
            row, dialog = fallback_row
            return row["item"], row["entity"], dialog, False, max(
                0, int(getattr(dialog, "unread_count", 0) or 0)
            ) if dialog is not None else 0

        return fallback, None, None, False, 0

    async def _group_read_load_dialog(self, client, entity):
        """Load Telegram dialog state for this exact chat before reading its history."""
        input_entity = await client.get_input_entity(entity)
        result = await client(
            functions.messages.GetPeerDialogsRequest(
                peers=[types.InputDialogPeer(input_entity)]
            )
        )
        dialogs = list(getattr(result, "dialogs", []) or [])
        if not dialogs:
            raise RuntimeError("Группа не найдена в текущем списке диалогов Session")
        return dialogs[0]

    def _group_read_calculate_view_time(self, messages, previous_message_id=0):
        """Calculate viewing time from newly fetched content only."""
        try:
            previous_id = max(0, int(previous_message_id or 0))
        except (TypeError, ValueError):
            previous_id = 0

        new_messages = []
        for message in list(messages or []):
            try:
                message_id = int(getattr(message, "id", 0) or 0)
            except (TypeError, ValueError):
                message_id = 0
            if previous_id <= 0 or message_id > previous_id:
                new_messages.append(message)

        text_chars = 0
        media_messages = 0
        for message in new_messages:
            text = str(getattr(message, "message", "") or "").strip()
            # Bound one huge post so a single malformed/oversized payload cannot
            # create an unreasonable calculated delay before max clamping.
            text_chars += min(len(text), 12000)
            if getattr(message, "media", None) is not None:
                media_messages += 1

        view_min = max(0.0, float(self.config_data.get("group_read_view_min_seconds", 5)))
        view_max = max(view_min, float(self.config_data.get("group_read_view_max_seconds", 30)))
        dynamic = bool(self.config_data.get("group_read_dynamic_view_enabled", True))

        if dynamic:
            base_seconds = max(0.0, float(self.config_data.get("group_read_view_base_seconds", 2)))
            chars_per_second = max(0.01, float(self.config_data.get("group_read_chars_per_second", 18)))
            media_extra = max(0.0, float(self.config_data.get("group_read_media_extra_seconds", 3)))
            calculated = (
                base_seconds
                + (float(text_chars) / chars_per_second)
                + (float(media_messages) * media_extra)
            )
            view_seconds = min(view_max, max(view_min, calculated))
            mode = "dynamic"
        else:
            view_seconds = random.uniform(view_min, view_max) if view_max > 0 else 0.0
            mode = "range"

        return {
            "seconds": float(view_seconds),
            "mode": mode,
            "new_messages": len(new_messages),
            "text_chars": int(text_chars),
            "media_messages": int(media_messages),
        }

    async def _safe_group_read_scheduled(self, acc, task):
        if not self._group_read_eligible(acc):
            return {"result": "cancel", "error": "Пассивное чтение сейчас недоступно для аккаунта"}
        aid = self._group_join_account_id(acc)
        target_key = str(task.metadata.get("group_target_key") or "")
        kind = str(task.metadata.get("group_kind") or "")
        value = str(task.metadata.get("group_value") or "")
        display = str(task.metadata.get("group_display") or target_key)
        telegram_id = str(task.metadata.get("group_telegram_id") or "")
        memberships = {
            str(item.get("target_key")): item
            for item in self.group_join_queue.membership_targets_for_account(aid)
        }
        if target_key not in memberships:
            return {"result": "success"}

        delay_min = max(0.0, float(self.config_data.get("group_read_delay_min_seconds", 1800)))
        delay_max = max(delay_min, float(self.config_data.get("group_read_delay_max_seconds", 5400)))
        if self.config_data.get("test_mode", False):
            self.group_join_queue.record_read_preview(
                aid, target_key,
                delay_min_seconds=delay_min,
                delay_max_seconds=delay_max,
            )
            self.log(f"🧪 [{acc.get('phone')}] Тест: история группы {display} не запрашивалась.")
            self.audit_event("group_read_preview", acc, {"group": display})
            return {"result": "preview"}

        global_lock = None
        try:
            global_lock = await self._group_read_wait_global_slot()
            count_min = max(0, int(self.config_data.get("group_read_messages_min", 5)))
            count_max = max(count_min, int(self.config_data.get("group_read_messages_max", 15)))
            fetch_limit = random.randint(count_min, count_max) if count_max > 0 else 0
            async with self.auth.account_client(
                acc,
                cancel_check=lambda: self._safe_mode_stop_requested or self._closing,
            ) as client:
                membership_rows = list(memberships.values())
                chosen, prefetched_entity, prefetched_dialog, selected_by_unread, priority_unread_count = (
                    await self._group_read_choose_target(client, membership_rows, target_key)
                )
                if chosen is not None:
                    target_key = str(chosen.get("target_key") or target_key)
                    kind = str(chosen.get("kind") or kind)
                    value = str(chosen.get("value") or value)
                    display = str(chosen.get("display") or target_key)
                    telegram_id = str(chosen.get("telegram_id") or "")

                entity = prefetched_entity or await self._resolve_group_read_entity(
                    client, kind, value, telegram_id
                )

                # Load the exact chosen chat state. The priority probe may already
                # have fetched it, so avoid a duplicate request when possible.
                dialog = prefetched_dialog or await self._group_read_load_dialog(client, entity)
                dialog_unread_before = int(getattr(dialog, "unread_count", 0) or 0)
                dialog_top_message_id = int(getattr(dialog, "top_message", 0) or 0)
                previous_message_id_raw = str((chosen or memberships.get(target_key, {})).get("read_last_message_id", "") or "")
                try:
                    previous_message_id = int(previous_message_id_raw)
                except (TypeError, ValueError):
                    previous_message_id = 0

                # If this group was already viewed by our stage and Telegram's current
                # top message has not moved forward, this was only a lightweight probe.
                # Do not fetch history, do not wait, do not send read-ack and, most
                # importantly, do not consume the daily successful-view budget.
                if (
                    bool(self.config_data.get("group_read_skip_without_new", True))
                    and previous_message_id > 0
                    and dialog_top_message_id > 0
                    and dialog_top_message_id <= previous_message_id
                ):
                    retry_seconds = max(
                        0.0, float(self.config_data.get("group_read_no_new_retry_seconds", 600))
                    )
                    self.group_join_queue.record_read_no_change(
                        aid,
                        target_key,
                        top_message_id=dialog_top_message_id,
                        unread_before=dialog_unread_before,
                        retry_seconds=retry_seconds,
                    )
                    self.log(
                        f"⏭ [{acc.get('phone')}] {display}: новых сообщений после прошлого просмотра нет "
                        f"(последнее #{dialog_top_message_id}); посещение и дневной лимит не расходуются."
                    )
                    self.audit_event(
                        "group_read_no_new_skip",
                        acc,
                        {
                            "group": display,
                            "top_message_id": str(dialog_top_message_id),
                            "previous_message_id": str(previous_message_id),
                            "unread_count": int(dialog_unread_before),
                            "retry_seconds": float(retry_seconds),
                        },
                    )
                    return {"result": "success"}

                # Then request the recent history of that chat.
                messages = [] if fetch_limit <= 0 else list(await client.get_messages(entity, limit=fetch_limit))

                view_info = self._group_read_calculate_view_time(
                    messages,
                    previous_message_id=previous_message_id,
                )
                view_seconds = float(view_info["seconds"])

                # Keep this chat task active for the calculated viewing time before
                # acknowledging read state. Zero means no extra waiting.
                if messages and view_seconds > 0:
                    await asyncio.sleep(view_seconds)

                read_ack_sent = False
                read_ack_message_id = ""
                if messages and bool(self.config_data.get("group_read_mark_read", True)):
                    message_ids = [
                        int(getattr(message, "id", 0) or 0)
                        for message in messages
                        if int(getattr(message, "id", 0) or 0) > 0
                    ]
                    if message_ids:
                        read_ack_message_id = max(message_ids)
                        await client.send_read_acknowledge(
                            entity,
                            max_id=read_ack_message_id,
                            clear_mentions=False,
                            clear_reactions=False,
                        )
                        read_ack_sent = True

            last_message = messages[0] if messages else None
            last_id = getattr(last_message, "id", "") if last_message is not None else ""
            last_date = getattr(last_message, "date", "") if last_message is not None else ""
            if hasattr(last_date, "isoformat"):
                last_date = last_date.isoformat(timespec="seconds")
            self.group_join_queue.record_read_success(
                aid,
                target_key,
                message_count=len(messages),
                last_message_id=last_id,
                last_message_at=last_date,
                read_ack_sent=read_ack_sent,
                read_ack_message_id=read_ack_message_id,
                unread_before=dialog_unread_before,
                selected_by_unread=selected_by_unread,
                delay_min_seconds=delay_min,
                delay_max_seconds=delay_max,
            )
            ack_text = (
                f" · отмечено прочитанным до сообщения #{read_ack_message_id}"
                if read_ack_sent
                else ""
            )
            view_text = f"{view_seconds:.1f} сек" if messages else "0 сек"
            priority_text = (
                f" · приоритет непрочитанных ({priority_unread_count})"
                if selected_by_unread
                else " · обычная ротация"
            )
            view_detail = (
                f" · динамика: новых {view_info['new_messages']}, "
                f"текст {view_info['text_chars']} симв., медиа {view_info['media_messages']}"
                if view_info.get("mode") == "dynamic"
                else " · интервал min/max"
            )
            self.log(
                f"👀 [{acc.get('phone')}] {display}: диалог получен{priority_text} · "
                f"непрочитано до просмотра {dialog_unread_before} · "
                f"история {len(messages)} сообщений · просмотр {view_text}{view_detail}{ack_text}."
            )
            self.audit_event(
                "group_passive_read",
                acc,
                {
                    "group": display,
                    "messages": len(messages),
                    "dialog_loaded": True,
                    "dialog_unread_before": int(dialog_unread_before),
                    "dialog_top_message_id": str(dialog_top_message_id or ""),
                    "selected_by_unread_priority": bool(selected_by_unread),
                    "priority_unread_count": int(priority_unread_count),
                    "view_seconds": round(float(view_seconds), 3),
                    "view_mode": str(view_info.get("mode", "")),
                    "view_new_messages": int(view_info.get("new_messages", 0)),
                    "view_text_chars": int(view_info.get("text_chars", 0)),
                    "view_media_messages": int(view_info.get("media_messages", 0)),
                    "last_message_id": str(last_id or ""),
                    "last_message_at": str(last_date or ""),
                    "read_ack_sent": bool(read_ack_sent),
                    "read_ack_message_id": str(read_ack_message_id or ""),
                },
            )
            return {"result": "success"}
        except tg_errors.FloodWaitError as exc:
            seconds = max(0.0, float(getattr(exc, "seconds", 0) or 0))
            extra = max(0.0, float(self.config_data.get("group_read_floodwait_extra_seconds", 0)))
            total = seconds + extra
            self.group_join_queue.record_read_retry(aid, target_key, f"FloodWait {seconds:g} сек", total)
            self.log(f"⏸ [{acc.get('phone')}] Пассивное чтение групп: FloodWait {seconds:g} сек")
            return {"result": "not_due", "not_before": datetime.now() + timedelta(seconds=total), "error": str(exc)}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            try:
                self.auth.save_error_status(acc, exc)
            except Exception:
                pass
            retry = max(0.0, float(self.config_data.get("group_read_error_retry_seconds", 1800)))
            self.group_join_queue.record_read_retry(aid, target_key, str(exc), retry)
            self.log(f"⚠️ [{acc.get('phone')}] Ошибка пассивного чтения {display}: {exc}")
            return {"result": "not_due", "not_before": datetime.now() + timedelta(seconds=retry), "error": str(exc)}
        finally:
            if global_lock is not None:
                self.group_join_queue.mark_read_global_request(
                    float(self.config_data.get("group_read_global_delay_seconds", 0))
                )
                global_lock.release()

    def _managed_ai_schedule_eligible(self, account):
        """Return True when an account may participate in the scheduled communication stage."""
        if not account:
            return False
        if "Валид" not in str(account.get("status", "")):
            return False
        if str(account.get("lifecycle_stage", "")) != "ready":
            return False
        if str(account.get("folder", "active")) != "active":
            return False
        if str(account.get("operator_state", "active")) != "active":
            return False
        try:
            start_days = max(0, int(self.config_data.get("ai_managed_start_days", 7) or 0))
        except (TypeError, ValueError):
            start_days = 7
        if self.account_age_days(account) < start_days:
            return False
        if account.get("outbound_paused") or account.get("outbound_pause_reason"):
            return False
        if self.config_data.get("safe_adaptation_enabled", True) and account.get("adaptation_status") != "complete":
            return False
        try:
            if not self.managed_ai_dialogs.can_send(account):
                return False
        except Exception:
            return False
        if self.managed_ai_dialogs.account_has_active_pair(account):
            return False
        return True

    def _sync_managed_ai_dialog_schedule(self, now):
        """Create persistent one-to-one AI pair plans inside the Autopilot window.

        A managed account may have at most one planned/active managed dialog at a
        time.  The selected pair, initiator and concrete start time are persisted
        by AutopilotScheduler; execution never re-rolls the pair at the due time.
        """
        kind = "managed_ai_dialog"
        active_tasks = [
            task for task in self.autopilot_scheduler.active_tasks()
            if task.kind == kind
        ]
        if not self.config_data.get("ai_managed_dialogs_enabled", False):
            for task in active_tasks:
                self.autopilot_scheduler.cancel(task.task_id, "AI-диалоги между аккаунтами выключены")
            return set()

        accounts = list(self.config_data.get("accounts", []))
        account_by_scheduler = {
            scheduler_account_id(account): account
            for account in accounts if scheduler_account_id(account)
        }
        reserved = set()
        initiators = set()

        # Keep already-persisted valid plans.  Invalid plans are cancelled and
        # may be rebuilt below without changing unrelated scheduler tasks.
        for task in active_tasks:
            peer_id = str(task.metadata.get("peer_scheduler_id") or "")
            account_a = account_by_scheduler.get(str(task.account_id))
            account_b = account_by_scheduler.get(peer_id)
            valid = bool(
                account_a and account_b
                and self._managed_ai_schedule_eligible(account_a)
                and self._managed_ai_schedule_eligible(account_b)
                and self.auth._managed_pair_is_mutual_contact(account_a, account_b)
            )
            if not valid:
                self.autopilot_scheduler.cancel(task.task_id, "пара больше не подходит для AI-диалога")
                continue
            if task.account_id in reserved or peer_id in reserved:
                self.autopilot_scheduler.cancel(task.task_id, "аккаунт уже занят другой AI-парой")
                continue
            reserved.update((str(task.account_id), peer_id))
            initiators.add(str(task.account_id))

        eligible = [
            account for account in accounts
            if self._managed_ai_schedule_eligible(account)
            and scheduler_account_id(account) not in reserved
        ]
        random.shuffle(eligible)

        while len(eligible) >= 2:
            account_a = eligible.pop()
            a_scheduler = scheduler_account_id(account_a)
            partners = []
            for account_b in eligible:
                b_scheduler = scheduler_account_id(account_b)
                if not b_scheduler or b_scheduler in reserved:
                    continue
                if not self.auth._managed_pair_is_mutual_contact(account_a, account_b):
                    continue
                pair_state = self.managed_ai_dialogs.pair_state(account_a, account_b)
                if pair_state.get("active"):
                    continue
                partners.append(account_b)
            if not partners:
                continue

            account_b = random.choice(partners)
            eligible.remove(account_b)
            b_scheduler = scheduler_account_id(account_b)
            initiator, receiver = random.choice(((account_a, account_b), (account_b, account_a)))
            initiator_scheduler = scheduler_account_id(initiator)
            receiver_scheduler = scheduler_account_id(receiver)
            if not initiator_scheduler or not receiver_scheduler:
                continue

            pair_state = self.managed_ai_dialogs.pair_state(account_a, account_b)
            try:
                cooldown_epoch = float(pair_state.get("next_start_at", 0) or 0)
            except (TypeError, ValueError):
                cooldown_epoch = 0.0
            not_before = now
            if cooldown_epoch > now.timestamp():
                try:
                    not_before = datetime.fromtimestamp(cooldown_epoch)
                except (OSError, OverflowError, ValueError):
                    not_before = now

            pair_token = "||".join(sorted((str(a_scheduler), str(b_scheduler))))
            task = self.autopilot_scheduler.ensure_task(
                initiator_scheduler,
                kind,
                f"🤝 AI-диалог с {receiver.get('phone') or receiver_scheduler}",
                now=now,
                not_before=not_before,
                metadata={
                    "phone": str(initiator.get("phone", "")),
                    "peer_phone": str(receiver.get("phone", "")),
                    "peer_scheduler_id": receiver_scheduler,
                    "initiator_session": str(initiator.get("session", "")),
                    "receiver_session": str(receiver.get("session", "")),
                    "pair_token": pair_token,
                },
                plan_token=f"managed-ai:{pair_token}:{cooldown_epoch:.3f}",
            )
            reserved.update((initiator_scheduler, receiver_scheduler))
            initiators.add(initiator_scheduler)
            self.log(
                f"🗓 AI-пара запланирована: [{initiator.get('phone')}] → [{receiver.get('phone')}] "
                f"на {self._format_schedule_datetime(task.scheduled_at)}"
            )

        return initiators

    @staticmethod
    def _parse_local_timestamp(value):
        value = str(value or "").strip()
        if not value:
            return 0.0
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(value, fmt).timestamp()
            except ValueError:
                pass
        return 0.0

    def _proxy_health_candidates(self):
        assigned_ids = {
            str(account.get("proxy_id", "") or "")
            for account in self.config_data.get("accounts", [])
            if str(account.get("proxy_id", "") or "")
        }
        candidates = []
        for proxy in self.config_data.get("proxies", []):
            proxy_id = str(proxy.get("id", "") or "")
            if not proxy_id:
                continue
            # Respect manual/automatic disable. A disabled GEO-mismatch proxy must
            # not silently become active again behind the user's back.
            if not bool(proxy.get("enabled", True)):
                continue
            status = str(proxy.get("status", "") or "").casefold()
            bad = bool(
                proxy.get("last_error")
                or proxy.get("assignment_eligible", True) is False
                or not proxy.get("geo_verified", False)
                or "ошиб" in status
                or "недоступ" in status
            )
            last_epoch = self._parse_local_timestamp(proxy.get("last_check_at"))
            assigned = proxy_id in assigned_ids
            candidates.append((0 if bad else 1, 0 if assigned else 1, last_epoch, proxy))
        candidates.sort(key=lambda item: (item[0], item[1], item[2], str(item[3].get("id", ""))))
        return [item[3] for item in candidates]

    async def _safe_proxy_health_scheduled(self):
        try:
            batch_size = max(1, min(50, int(self.config_data.get("autopilot_proxy_health_batch_size", 4) or 4)))
        except (TypeError, ValueError):
            batch_size = 4
        try:
            recovery_budget = max(1, min(100, int(self.config_data.get("autopilot_proxy_recovery_accounts_per_run", 8) or 8)))
        except (TypeError, ValueError):
            recovery_budget = 8

        candidates = self._proxy_health_candidates()[:batch_size]
        checked = recovered_proxies = failed = recovered_routes = 0
        recovered_proxy_ids = set()
        for proxy in candidates:
            old_good = bool(proxy.get("geo_verified", False) and proxy.get("assignment_eligible", True))
            ok, _latency, _identity, geo_match = await self._check_proxy_record(proxy)
            checked += 1
            if ok and geo_match:
                if not old_good:
                    recovered_proxies += 1
                recovered_proxy_ids.add(str(proxy.get("id", "") or ""))
            else:
                failed += 1

        # If a gateway recovered, re-check the already pinned route of a limited
        # number of affected accounts. rotate_conflicts=False keeps the existing
        # sticky token instead of silently changing the route.
        if recovery_budget > 0:
            affected = [
                account
                for account in self.config_data.get("accounts", [])
                if str(account.get("proxy_id", "") or "") in recovered_proxy_ids
                and (
                    account.get("outbound_pause_reason") == "ProxyRoute"
                    or str(account.get("proxy_route_status", "")) in {"blocked", "verification_unavailable", "unverified"}
                    or str(account.get("connection_mode", "")) == "blocked"
                )
            ]
            for account in affected[:recovery_budget]:
                try:
                    await self.auth.ensure_account_proxy_identity(
                        account,
                        force=True,
                        rotate_conflicts=False,
                        persist=True,
                    )
                    recovered_routes += 1
                except Exception as exc:
                    account["last_proxy_error"] = str(exc)[:500]

        self.config_data["autopilot_proxy_health_last_epoch"] = time.time()
        self.config_data["autopilot_proxy_health_last_summary"] = {
            "checked": checked,
            "failed": failed,
            "recovered_proxies": recovered_proxies,
            "recovered_routes": recovered_routes,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.persist_config(create_snapshot=False)
        if hasattr(self, "proxy_tree"):
            try:
                self.after(0, self.refresh_proxy_table)
            except tk.TclError:
                pass
        if recovered_proxies or recovered_routes:
            self.log(
                f"🌐 Фоновое восстановление proxy: восстановлено proxy {recovered_proxies}, "
                f"маршрутов аккаунтов {recovered_routes}."
            )
        elif failed:
            self.log(f"⚠️ Фоновая проверка proxy: недоступно {failed} из {checked} проверенных.")
        return {"result": "success"}

    def _background_system_snapshot(self):
        problems = self._collect_runtime_problems()
        locked_sessions = []
        for session_name, lock in list(getattr(self.auth, "_session_locks", {}).items()):
            try:
                if lock.locked():
                    locked_sessions.append(str(session_name))
            except Exception:
                pass
        clients = list(getattr(self.auth, "_clients", {}).items())
        connected = 0
        for _name, client in clients:
            try:
                connected += int(bool(client and client.is_connected()))
            except Exception:
                pass
        return {
            "problems": len(problems),
            "critical": sum(1 for item in problems if item.get("severity") == "error"),
            "warnings": sum(1 for item in problems if item.get("severity") == "warning"),
            "locked_sessions": locked_sessions,
            "client_objects": len(clients),
            "connected_clients": connected,
            "memory_mb": self._process_memory_mb(),
        }

    async def _safe_system_check_scheduled(self):
        snapshot = await asyncio.to_thread(self._background_system_snapshot)
        self.config_data["autopilot_system_check_last_epoch"] = time.time()
        self.config_data["autopilot_system_check_last_summary"] = {
            **snapshot,
            "locked_sessions": snapshot["locked_sessions"][:50],
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        signature = json.dumps(
            {
                "critical": snapshot["critical"],
                "warnings": snapshot["warnings"],
                "memory_bucket": int(snapshot["memory_mb"] // 256),
            },
            sort_keys=True,
        )
        if snapshot["critical"] and signature != self._background_system_signature:
            self._notify_desktop(
                "Техническая самопроверка",
                f"Критических проблем: {snapshot['critical']}. Откройте Центр проблем.",
            )
        self._background_system_signature = signature
        self.persist_config(create_snapshot=False)
        try:
            self.after(0, self._refresh_problem_button)
        except tk.TclError:
            pass
        return {"result": "success"}

    def run_deep_diagnostics(self):
        if self._deep_diagnostics_running:
            return messagebox.showinfo(
                "Глубокая диагностика",
                "Глубокая диагностика уже выполняется.",
                parent=self,
            )
        if not messagebox.askyesno(
            "Глубокая диагностика",
            "Проверить живые proxy-маршруты и состояние Session?\n\n"
            "На время проверки новые задачи Автопилота запускаться не будут. "
            "Текущим задачам будет дано время завершиться.",
            parent=self,
        ):
            return

        self._deep_diagnostics_running = True
        previous_maintenance = bool(self._maintenance_mode)
        self._maintenance_mode = True
        self._update_maintenance_ui()
        self.log("🧪 Глубокая диагностика запущена…")

        async def task():
            proxy_checked = proxy_failed = route_ok = route_failed = 0
            try:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    with self._state_lock:
                        running = [
                            worker for worker in self._autopilot_running_workers.values()
                            if worker is not None and not worker.done()
                        ]
                    if not running:
                        break
                    await asyncio.sleep(0.5)

                for proxy in self._proxy_health_candidates():
                    ok, _latency, _identity, geo_match = await self._check_proxy_record(proxy)
                    proxy_checked += 1
                    if not (ok and geo_match):
                        proxy_failed += 1

                for account in self.config_data.get("accounts", []):
                    if not account.get("proxy_id"):
                        continue
                    try:
                        await self.auth.ensure_account_proxy_identity(
                            account,
                            force=True,
                            rotate_conflicts=False,
                            persist=True,
                        )
                        route_ok += 1
                    except Exception:
                        route_failed += 1

                health_completed = await self._perform_bulk_health_check(automatic=True)
                report = await asyncio.to_thread(self.run_diagnostics, True)
                self.persist_config(create_snapshot=False)

                def finish():
                    self._deep_diagnostics_running = False
                    self._maintenance_mode = previous_maintenance
                    self.config_data["maintenance_mode"] = previous_maintenance
                    self._update_maintenance_ui()
                    self.refresh_accounts(sync_disk=False)
                    self.refresh_proxy_table()
                    self._refresh_problem_button()
                    self.log(
                        f"✅ Глубокая диагностика завершена: proxy {proxy_checked - proxy_failed}/{proxy_checked}, "
                        f"маршруты {route_ok}/{route_ok + route_failed}, предупреждений {len(report.get('issues', []))}."
                    )
                    messagebox.showinfo(
                        "Глубокая диагностика",
                        f"Proxy: {proxy_checked - proxy_failed}/{proxy_checked}\n"
                        f"Маршруты аккаунтов: {route_ok}/{route_ok + route_failed}\n"
                        f"Health-check: {'завершён' if health_completed else 'не завершён'}\n"
                        f"Предупреждений: {len(report.get('issues', []))}",
                        parent=self,
                    )
                if not self._closing:
                    self.after(0, finish)
            except Exception as exc:
                error_text = str(exc)

                def failed():
                    self._deep_diagnostics_running = False
                    self._maintenance_mode = previous_maintenance
                    self.config_data["maintenance_mode"] = previous_maintenance
                    self._update_maintenance_ui()
                    self.log(f"❌ Глубокая диагностика: {error_text}")
                    messagebox.showerror("Глубокая диагностика", error_text, parent=self)
                if not self._closing:
                    self.after(0, failed)

        future = bg_worker.submit(task())
        self._track_background_future("_deep_diagnostics", future)

    def _sync_autopilot_schedule(self):
        """Persist the next applicable task for every account and global service."""
        with self.autopilot_scheduler.batch_update():
            return self._sync_autopilot_schedule_batched()

    def _sync_autopilot_schedule_batched(self):
        now = datetime.now()
        self.autopilot_scheduler.set_window(
            str(self.config_data.get("autopilot_window_start", "12:00") or "12:00"),
            str(self.config_data.get("autopilot_window_end", "20:00") or "20:00"),
        )
        self.autopilot_scheduler.set_spread_bucket_seconds(
            self.config_data.get("autopilot_schedule_spread_seconds", 60)
        )
        self.autopilot_scheduler.defer_overdue_outside_window(now)
        self._sync_contact_queue_accounts()
        self._sync_group_join_accounts()
        managed_ai_initiators = self._sync_managed_ai_dialog_schedule(now)

        valid_scheduler_ids = set()
        for acc in self.config_data.get("accounts", []):
            scheduler_id = scheduler_account_id(acc)
            if not scheduler_id:
                continue
            valid_scheduler_ids.add(scheduler_id)
            allowed_kinds = set()
            if scheduler_id in managed_ai_initiators:
                allowed_kinds.add("managed_ai_dialog")

            guard = self._session_guard_task_spec(acc, now)
            if guard is not None:
                allowed_kinds.add(guard["kind"])
                self.autopilot_scheduler.ensure_task(
                    scheduler_id,
                    guard["kind"],
                    guard["label"],
                    now=now,
                    not_before=guard["not_before"],
                    metadata={"phone": str(acc.get("phone", "")), "account_db_id": str(acc.get("id", ""))},
                    plan_token=guard["plan_token"],
                )

            lifecycle = self._lifecycle_task_spec(acc)
            lifecycle_task = None
            if lifecycle is not None:
                allowed_kinds.add(lifecycle["kind"])
                lifecycle_task = self.autopilot_scheduler.ensure_task(
                    scheduler_id,
                    lifecycle["kind"],
                    lifecycle["label"],
                    now=now,
                    not_before=lifecycle["not_before"],
                    metadata={"phone": str(acc.get("phone", "")), "account_db_id": str(acc.get("id", ""))},
                    plan_token=lifecycle["plan_token"],
                )

            # Plan the next 2FA step as well, so the dashboard can show both the
            # current task and the already-persisted next task.  When profile
            # setup is still pending, 2FA is never placed before that profile
            # task; if the profile is later postponed, ensure_task moves 2FA too.
            plan = self.lifecycle_plan(acc)
            if (
                plan["twofa_enabled"]
                and not acc.get("twofa_managed")
                and str(acc.get("lifecycle_stage", "")) not in {"paused", "review", "twofa_password_required"}
            ):
                twofa_not_before = real_threshold_datetime(
                    self.account_age_anchor_epoch(acc), plan["twofa_days"]
                )
                if lifecycle_task is not None and lifecycle_task.kind == "profile_setup":
                    try:
                        twofa_not_before = max(
                            twofa_not_before, lifecycle_task.scheduled_datetime() + timedelta(minutes=1)
                        )
                    except ValueError:
                        pass
                allowed_kinds.add("twofa")
                self.autopilot_scheduler.ensure_task(
                    scheduler_id,
                    "twofa",
                    "Проверка / установка 2FA",
                    now=now,
                    not_before=twofa_not_before,
                    metadata={"phone": str(acc.get("phone", "")), "account_db_id": str(acc.get("id", ""))},
                    plan_token=(
                        f"twofa:{self.account_age_anchor_epoch(acc):.3f}:{plan['twofa_days']}"
                    ),
                )

            if (
                self.config_data.get("presence_refresh_enabled", True)
                and "Валид" in str(acc.get("status", ""))
                and str(acc.get("folder", "active")) == "active"
                and str(acc.get("operator_state", "active")) == "active"
                and not acc.get("outbound_paused")
                and not acc.get("outbound_pause_reason")
            ):
                try:
                    presence_start_days = max(0.0, float(self.config_data.get("presence_refresh_start_days", 3)))
                except (TypeError, ValueError):
                    presence_start_days = 3.0
                try:
                    presence_interval_days = max(0.0, float(self.config_data.get("presence_refresh_interval_days", 3)))
                except (TypeError, ValueError):
                    presence_interval_days = 3.0
                presence_start_at = real_threshold_datetime(
                    self.account_age_anchor_epoch(acc), presence_start_days
                )
                try:
                    presence_last_epoch = float(acc.get("presence_last_refresh_epoch", 0) or 0)
                except (TypeError, ValueError):
                    presence_last_epoch = 0.0
                if presence_last_epoch > 0:
                    presence_due = datetime.fromtimestamp(presence_last_epoch) + timedelta(
                        days=presence_interval_days
                    )
                    presence_due = max(presence_due, presence_start_at)
                else:
                    presence_due = presence_start_at
                allowed_kinds.add("presence_refresh")
                self.autopilot_scheduler.ensure_task(
                    scheduler_id,
                    "presence_refresh",
                    "🟢 Обновить статус «был недавно»",
                    now=now,
                    not_before=presence_due,
                    metadata={
                        "phone": str(acc.get("phone", "")),
                        "account_db_id": str(acc.get("id", "")),
                    },
                    plan_token=(
                        f"presence:{self.account_age_anchor_epoch(acc):.3f}:"
                        f"start={presence_start_days}:interval={presence_interval_days}:"
                        f"last={presence_last_epoch:.3f}"
                    ),
                )

            group_spec = self._group_join_task_spec(acc, now)
            if group_spec is not None:
                allowed_kinds.add(group_spec["kind"])
                self.autopilot_scheduler.ensure_task(
                    scheduler_id,
                    group_spec["kind"],
                    group_spec["label"],
                    now=now,
                    not_before=group_spec["not_before"],
                    metadata={
                        "phone": str(acc.get("phone", "")),
                        "account_db_id": str(acc.get("id", "")),
                        **group_spec["metadata"],
                    },
                    plan_token=group_spec["plan_token"],
                )

            discover_spec = self._group_discover_task_spec(acc, now)
            if discover_spec is not None:
                allowed_kinds.add(discover_spec["kind"])
                self.autopilot_scheduler.ensure_task(
                    scheduler_id,
                    discover_spec["kind"],
                    discover_spec["label"],
                    now=now,
                    not_before=discover_spec["not_before"],
                    metadata={
                        "phone": str(acc.get("phone", "")),
                        "account_db_id": str(acc.get("id", "")),
                    },
                    plan_token=discover_spec["plan_token"],
                )

            group_read_spec = self._group_read_task_spec(acc, now)
            if group_read_spec is not None:
                allowed_kinds.add(group_read_spec["kind"])
                self.autopilot_scheduler.ensure_task(
                    scheduler_id,
                    group_read_spec["kind"],
                    group_read_spec["label"],
                    now=now,
                    not_before=group_read_spec["not_before"],
                    metadata={
                        "phone": str(acc.get("phone", "")),
                        "account_db_id": str(acc.get("id", "")),
                        **group_read_spec["metadata"],
                    },
                    plan_token=group_read_spec["plan_token"],
                )

            queue_account_id = contact_queue_account_id(acc)
            contact_lifecycle_ready, contact_age_due, _contact_gate_reason = self._contact_lifecycle_ready(acc, now)
            if (
                self.config_data.get("contact_queue_autorun_enabled", False)
                and queue_account_id
                and contact_lifecycle_ready
                and not self.contact_queue.state.paused
                and "Валид" in str(acc.get("status", ""))
                and str(acc.get("folder", "active")) == "active"
                and str(acc.get("operator_state", "active")) == "active"
                and not acc.get("outbound_paused")
                and not acc.get("outbound_pause_reason")
            ):
                operation = self.contact_queue.next_pending_operation(queue_account_id)
                if operation is not None:
                    eligible = max(
                        self.contact_queue.account_next_eligible_at(queue_account_id, now),
                        contact_age_due,
                    )
                    allowed_kinds.add("contact_add")
                    self.autopilot_scheduler.ensure_task(
                        scheduler_id,
                        "contact_add",
                        "Добавление контакта",
                        now=now,
                        not_before=eligible,
                        metadata={
                            "queue_account_id": queue_account_id,
                            "operation_id": operation.operation_id,
                            "contact_id": operation.contact_id,
                        },
                        plan_token=(
                            f"contact:{operation.operation_id}:{eligible.isoformat(timespec='seconds')}:"
                            f"start-days={self._contact_start_days()}"
                        ),
                    )

            self.autopilot_scheduler.cancel_account_kinds_except(scheduler_id, allowed_kinds)

        # Cancel tasks for accounts that no longer exist.
        for task in list(self.autopilot_scheduler.active_tasks()):
            if task.account_id == "__global__":
                continue
            if task.account_id not in valid_scheduler_ids:
                self.autopilot_scheduler.cancel(task.task_id, "account removed")

        global_kinds = set()
        health = self._health_task_spec()
        if health is not None:
            global_kinds.add(health["kind"])
            self.autopilot_scheduler.ensure_task(
                "__global__",
                health["kind"],
                health["label"],
                now=now,
                not_before=health["not_before"],
                metadata={"scope": "all_accounts"},
                plan_token=health["plan_token"],
            )

        if self.config_data.get("autopilot_proxy_health_enabled", True):
            try:
                interval = max(2.0, float(self.config_data.get("autopilot_proxy_health_interval_minutes", 15) or 15))
                last_epoch = float(self.config_data.get("autopilot_proxy_health_last_epoch", 0) or 0)
            except (TypeError, ValueError):
                interval, last_epoch = 15.0, 0.0
            proxy_due = (
                datetime.fromtimestamp(last_epoch) + timedelta(minutes=interval)
                if last_epoch > 0 else now + timedelta(minutes=2)
            )
            global_kinds.add("proxy_health_check")
            self.autopilot_scheduler.ensure_task(
                "__global__", "proxy_health_check", "🌐 Фоновая проверка proxy",
                now=now, not_before=proxy_due,
                metadata={"scope": "proxy_pool"},
                plan_token=f"proxy-health:{last_epoch:.3f}:{interval}",
            )

        if self.config_data.get("autopilot_system_check_enabled", True):
            try:
                interval = max(5.0, float(self.config_data.get("autopilot_system_check_interval_minutes", 20) or 20))
                last_epoch = float(self.config_data.get("autopilot_system_check_last_epoch", 0) or 0)
            except (TypeError, ValueError):
                interval, last_epoch = 20.0, 0.0
            system_due = (
                datetime.fromtimestamp(last_epoch) + timedelta(minutes=interval)
                if last_epoch > 0 else now + timedelta(minutes=3)
            )
            global_kinds.add("system_check")
            self.autopilot_scheduler.ensure_task(
                "__global__", "system_check", "🩺 Фоновая самопроверка",
                now=now, not_before=system_due,
                metadata={"scope": "runtime"},
                plan_token=f"system-check:{last_epoch:.3f}:{interval}",
            )

        self.autopilot_scheduler.cancel_account_kinds_except("__global__", global_kinds)
        self.autopilot_scheduler.prune(keep_days=30, now=now)

    async def _safe_setup_profile_scheduled(self, acc):
        self.update_account_lifecycle(acc)
        if acc.get("lifecycle_stage") != "profile_setup":
            spec = self._lifecycle_task_spec(acc)
            return {"result": "not_due", "not_before": spec["not_before"] if spec else None}
        retry_after = float(acc.get("profile_retry_after", 0) or 0)
        if retry_after > time.time():
            return {"result": "retry", "retry_at": datetime.fromtimestamp(retry_after)}
        preview_key = f"profile:{acc.get('session')}"
        if self.config_data.get("test_mode", False):
            if preview_key not in self._test_previewed_sessions:
                self._test_previewed_sessions.add(preview_key)
                self.log(f"🧪 [{acc.get('phone')}] Тест: запланированное оформление профиля не отправлено в Telegram.")
                self.audit_event("profile_setup_preview", acc, {"source": "autopilot_scheduler"})
            return {"result": "preview"}
        allowed, reason = self.auth.can_run_outbound(acc)
        if not allowed:
            return {"result": "retry", "error": reason, "retry_at": datetime.now() + timedelta(minutes=15)}
        try:
            async with self.auth.account_client(acc) as client:
                completed = await self.auth._package_account(client, acc)
            self.update_account_lifecycle(acc, save=True)
            if completed and acc.get("is_packaged"):
                return {"result": "success"}
            retry_after = float(acc.get("profile_retry_after", 0) or 0)
            retry_at = datetime.fromtimestamp(retry_after) if retry_after else datetime.now() + timedelta(minutes=60)
            return {"result": "retry", "retry_at": retry_at, "error": "profile setup incomplete"}
        except Exception as exc:
            self.auth.save_error_status(acc, exc)
            self.log(f"❌ [{acc.get('phone')}] Ошибка запланированного оформления: {exc}")
            try:
                retry_minutes = max(0.0, float(self.config_data.get("profile_retry_minutes", 60)))
            except (TypeError, ValueError):
                retry_minutes = 60.0
            return {"result": "retry", "retry_at": datetime.now() + timedelta(minutes=retry_minutes), "error": str(exc)}

    async def _safe_setup_2fa_scheduled(self, acc):
        self.update_account_lifecycle(acc)
        plan = self.lifecycle_plan(acc)
        if acc.get("twofa_managed"):
            return {"result": "success"}
        due_at = real_threshold_datetime(self.account_age_anchor_epoch(acc), plan["twofa_days"])
        if datetime.now() < due_at:
            return {"result": "not_due", "not_before": due_at}
        if acc.get("lifecycle_stage") not in {"waiting_2fa", "ready"}:
            try:
                retry_minutes = max(0.0, float(self.config_data.get("ap_twofa_retry_minutes", 30)))
            except (TypeError, ValueError):
                retry_minutes = 30.0
            blocking_until = datetime.now() + timedelta(minutes=retry_minutes)
            scheduler_id = scheduler_account_id(acc)
            profile_task = self.autopilot_scheduler.get_active(scheduler_id, "profile_setup") if scheduler_id else None
            if profile_task is not None:
                try:
                    blocking_until = max(blocking_until, profile_task.scheduled_datetime() + timedelta(minutes=1))
                except ValueError:
                    pass
            return {"result": "not_due", "not_before": blocking_until}
        if self.config_data.get("test_mode", False):
            preview_key = f"2fa:{acc.get('session')}"
            if preview_key not in self._test_previewed_sessions:
                self._test_previewed_sessions.add(preview_key)
                self.log(f"🧪 [{acc.get('phone')}] Тест: запланированная 2FA не отправлена в Telegram.")
                self.audit_event("twofa_preview", acc, {"source": "autopilot_scheduler"})
            return {"result": "preview"}
        await self._safe_setup_2fa(acc)
        self.update_account_lifecycle(acc, save=True)
        if acc.get("twofa_managed") or acc.get("lifecycle_stage") == "twofa_password_required":
            return {"result": "success"}
        allowed, reason = self.auth.can_run_outbound(acc)
        retry_minutes = max(0.0, float(self.config_data.get("ap_twofa_retry_minutes", 30)))
        return {"result": "retry", "retry_at": datetime.now() + timedelta(minutes=retry_minutes), "error": reason or "2FA not completed"}

    async def _safe_presence_refresh_scheduled(self, acc):
        if not self.config_data.get("presence_refresh_enabled", True):
            return {"result": "cancel", "error": "presence refresh disabled"}
        try:
            start_days = max(0.0, float(self.config_data.get("presence_refresh_start_days", 3)))
        except (TypeError, ValueError):
            start_days = 3.0
        try:
            interval_days = max(0.0, float(self.config_data.get("presence_refresh_interval_days", 3)))
        except (TypeError, ValueError):
            interval_days = 3.0
        start_at = real_threshold_datetime(self.account_age_anchor_epoch(acc), start_days)
        now = datetime.now()
        if now < start_at:
            return {"result": "not_due", "not_before": start_at}
        try:
            last_epoch = float(acc.get("presence_last_refresh_epoch", 0) or 0)
        except (TypeError, ValueError):
            last_epoch = 0.0
        if last_epoch > 0:
            due_at = datetime.fromtimestamp(last_epoch) + timedelta(days=interval_days)
            if now < due_at:
                return {"result": "not_due", "not_before": due_at}

        if self.config_data.get("test_mode", False):
            acc["presence_last_refresh_epoch"] = time.time()
            acc["presence_last_refresh_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.save_account_entry(acc)
            self.log(f"🧪 [{acc.get('phone')}] Тест: обновление статуса online/offline не отправлено в Telegram.")
            self.audit_event("presence_refresh_preview", acc, {"source": "autopilot_scheduler"})
            return {"result": "preview"}

        allowed, reason = self.auth.can_run_outbound(acc)
        if not allowed:
            return {
                "result": "retry",
                "retry_at": datetime.now() + timedelta(minutes=30),
                "error": reason,
            }
        try:
            async with self.auth.account_client(acc) as client:
                await self.auth.refresh_presence(client, acc)
            self.audit_event("presence_refreshed", acc, {"source": "autopilot_scheduler"})
            self.log(f"🟢 [{acc.get('phone')}] Недавняя активность обновлена; аккаунт снова офлайн.")
            return {"result": "success"}
        except Exception as exc:
            self.auth.save_error_status(acc, exc)
            self.log(f"❌ [{acc.get('phone')}] Ошибка обновления статуса присутствия: {exc}")
            return {
                "result": "retry",
                "retry_at": datetime.now() + timedelta(minutes=30),
                "error": str(exc),
            }

    async def _resolve_contact_user(self, client, target):
        """Resolve a contact target, including a phone number that is not a contact yet.

        Telethon resolves a bare phone number ONLY among the existing contact book
        (client/users.py: `_get_entity_from_string`), so the first half of a mutual
        add between two fresh accounts always failed. ImportContacts resolves the
        number through the server and creates the contact in one request.
        """
        try:
            entity = await client.get_entity(target)
        except (ValueError, TypeError):
            entity = None
        if isinstance(entity, types.User):
            return entity

        phone = normalise_contact_phone_target(target)
        if not phone:
            raise RuntimeError(f"Не удалось найти пользователя Telegram: {target}")
        imported = await client(functions.contacts.ImportContactsRequest([
            types.InputPhoneContact(
                client_id=random.getrandbits(31),
                phone=phone,
                first_name=phone,
                last_name="",
            )
        ]))
        for user in getattr(imported, "users", []) or []:
            if isinstance(user, types.User):
                return user
        raise RuntimeError(
            f"Пользователь {phone} не найден в Telegram: номер скрыт настройками "
            "приватности или аккаунта не существует."
        )

    async def _add_contact_from_account(self, source_acc, target_id):
        """Add one Telegram user to one managed account and return the resolved entity."""
        async with self.auth.account_client(source_acc) as client:
            entity = await self._resolve_contact_user(client, target_id)
            if not isinstance(entity, types.User):
                raise RuntimeError("Указанный объект Telegram не является пользователем.")
            first_name = (entity.first_name or "Telegram").strip() or "Telegram"
            last_name = (entity.last_name or "").strip()
            # ImportContacts above may save the number as the placeholder name;
            # this request rewrites the contact with the real Telegram profile.
            phone = (entity.phone or "").strip() or normalise_contact_phone_target(target_id)
            resolved_geo_source = phone or str(target_id)
            if (
                self.config_data.get("contact_queue_match_geo", True)
                and self._contact_target_country(resolved_geo_source)
                and not self._contact_target_allowed_for_account(source_acc, resolved_geo_source)
            ):
                raise RuntimeError(
                    f"GEO контакта не совпадает с GEO аккаунта: {self._contact_target_country(resolved_geo_source)}"
                )
            await client(functions.contacts.AddContactRequest(
                id=entity,
                first_name=first_name,
                last_name=last_name,
                phone=phone,
                add_phone_privacy_exception=False,
            ))
        self.auth.invalidate_ai_contact_cache(source_acc.get("session", ""))
        return entity

    async def _execute_contact_queue_operation(self, queue_account_id, contact_id):
        account_map = {
            contact_queue_account_id(acc): acc
            for acc in self.config_data.get("accounts", [])
            if contact_queue_account_id(acc)
        }
        source_id = str(queue_account_id)
        target_id = str(contact_id)
        acc_a = account_map.get(source_id)
        acc_b = account_map.get(target_id)
        if not acc_a:
            raise RuntimeError(f"Аккаунт не найден: {source_id}")
        if not acc_b:
            raise RuntimeError(
                "Взаимное добавление возможно только между аккаунтами, которыми управляет менеджер."
            )
        if source_id == target_id:
            raise RuntimeError("Аккаунт не может добавить в контакты сам себя.")

        now = datetime.now()
        ready_a, due_a, reason_a = self._contact_lifecycle_ready(acc_a, now)
        if not ready_a:
            retry_at = due_a.timestamp() if due_a is not None else (now + timedelta(minutes=30)).timestamp()
            raise DeferredOperation(f"Первый аккаунт ещё не готов: {reason_a}", retry_at=retry_at)
        ready_b, due_b, reason_b = self._contact_lifecycle_ready(acc_b, now)
        if not ready_b:
            retry_at = due_b.timestamp() if due_b is not None else (now + timedelta(minutes=30)).timestamp()
            raise DeferredOperation(f"Второй аккаунт ещё не готов: {reason_b}", retry_at=retry_at)

        allowed_a, reason = self.auth.can_run_outbound(acc_a)
        if not allowed_a:
            raise DeferredOperation(
                f"Первый аккаунт временно недоступен: {reason}",
                retry_at=(now + timedelta(minutes=30)).timestamp(),
            )
        allowed_b, reason = self.auth.can_run_outbound(acc_b)
        if not allowed_b:
            raise DeferredOperation(
                f"Второй аккаунт временно недоступен: {reason}",
                retry_at=(now + timedelta(minutes=30)).timestamp(),
            )

        reverse = self.contact_queue.operation_for(target_id, source_id)
        reverse_needed = reverse is None or reverse.status.value != "success"
        if reverse_needed:
            if self.contact_queue.account_daily_remaining(target_id, now=now) <= 0:
                retry = self.contact_queue.account_next_eligible_at(target_id, now)
                raise DeferredOperation(
                    "У второго аккаунта исчерпан дневной лимит контактов.",
                    retry_at=retry.timestamp(),
                )
            retry = self.contact_queue.account_next_eligible_at(target_id, now)
            if retry > now:
                raise DeferredOperation(
                    "Второй аккаунт ожидает собственный таймер между контактами.",
                    retry_at=retry.timestamp(),
                )

        if self.config_data.get("test_mode", False):
            self.log(
                f"🧪 [{acc_a.get('phone')}] ↔ [{acc_b.get('phone')}] Тест: взаимное добавление контактов не отправлено."
            )
            if reverse_needed:
                self.contact_queue.record_reciprocal_success(target_id, source_id)
            return True

        # Execute the two halves sequentially. If the second half fails, the pair
        # remains retryable; repeating AddContactRequest for the first half is safe.
        await self._add_contact_from_account(acc_a, target_id)
        if reverse_needed:
            await self._add_contact_from_account(acc_b, source_id)
            self.contact_queue.record_reciprocal_success(target_id, source_id)

        self.audit_event(
            "mutual_contacts_added", acc_a,
            {"peer": str(acc_b.get("phone") or target_id), "source": "autopilot_scheduler"},
        )
        self.audit_event(
            "mutual_contacts_added", acc_b,
            {"peer": str(acc_a.get("phone") or source_id), "source": "autopilot_scheduler"},
        )
        self.log(
            f"✓ [автопилот] Взаимные контакты: [{acc_a.get('phone')}] ↔ [{acc_b.get('phone')}]"
        )
        return True

    async def _execute_scheduled_task(self, task):
        if task.kind == "health_check":
            completed = await self._perform_bulk_health_check(automatic=True)
            return {"result": "success" if completed else "retry", "retry_at": datetime.now() + timedelta(minutes=15)}
        if task.kind == "proxy_health_check":
            return await self._safe_proxy_health_scheduled()
        if task.kind == "system_check":
            return await self._safe_system_check_scheduled()

        account = next(
            (acc for acc in self.config_data.get("accounts", []) if scheduler_account_id(acc) == task.account_id),
            None,
        )
        if account is None:
            return {"result": "cancel", "error": "account removed"}
        if task.kind == "session_guard":
            return await self._safe_session_guard_scheduled(account)
        if task.kind == "profile_setup":
            return await self._safe_setup_profile_scheduled(account)
        if task.kind == "twofa":
            return await self._safe_setup_2fa_scheduled(account)
        if task.kind == "presence_refresh":
            return await self._safe_presence_refresh_scheduled(account)
        if task.kind == "managed_ai_dialog":
            peer_scheduler_id = str(task.metadata.get("peer_scheduler_id") or "")
            peer = next(
                (acc for acc in self.config_data.get("accounts", []) if scheduler_account_id(acc) == peer_scheduler_id),
                None,
            )
            if peer is None:
                return {"result": "cancel", "error": "AI peer account removed"}
            initiator_session = str(task.metadata.get("initiator_session") or account.get("session") or "")
            return await self.auth.start_scheduled_managed_ai_dialog(account, peer, initiator_session)
        if task.kind == "group_join":
            return await self._safe_group_join_scheduled(account, task)
        if task.kind == "group_discover":
            return await self._safe_group_discover_scheduled(account, task)
        if task.kind == "group_read":
            return await self._safe_group_read_scheduled(account, task)
        if task.kind == "contact_add":
            queue_account_id = str(task.metadata.get("queue_account_id") or contact_queue_account_id(account))
            operation = self.contact_queue.next_pending_operation(queue_account_id)
            if operation is None:
                return {"result": "success"}
            result = await self.contact_queue.run_one_for_account_async(
                queue_account_id,
                self._execute_contact_queue_operation,
                should_continue=lambda _op: self._safe_mode_running and not self._safe_mode_stop_requested and not self._closing,
            )
            if result.get("result") in {"success", "empty"}:
                return {"result": "success"}
            if result.get("result") in {"daily_limit", "timer"}:
                return {"result": "not_due", "not_before": self.contact_queue.account_next_eligible_at(queue_account_id)}
            if result.get("result") == "deferred":
                retry_epoch = result.get("retry_at")
                try:
                    retry_at = datetime.fromtimestamp(float(retry_epoch)) if retry_epoch else (datetime.now() + timedelta(minutes=30))
                except (TypeError, ValueError, OSError):
                    retry_at = datetime.now() + timedelta(minutes=30)
                return {"result": "not_due", "not_before": retry_at, "error": result.get("error", "mutual pair deferred")}
            if result.get("result") == "paused":
                return {"result": "cancel", "error": self.contact_queue.state.pause_reason or "contact queue paused"}
            if result.get("result") == "failed":
                # ContactQueue owns the retry counter. The scheduler only chooses the next allowed time.
                return {"result": "success"}
            return {"result": "retry", "retry_at": datetime.now() + timedelta(minutes=15), "error": str(result.get("result"))}
        return {"result": "cancel", "error": f"unknown task kind: {task.kind}"}

    @staticmethod
    def _autopilot_task_priority(task):
        """Lower number means a due task is more important when the pool is busy."""
        return {
            "health_check": 0,
            "proxy_health_check": 3,
            "session_guard": 5,
            "profile_setup": 10,
            "twofa": 12,
            "contact_add": 20,
            "group_join": 20,
            "group_discover": 35,
            "managed_ai_dialog": 30,
            "presence_refresh": 30,
            "group_read": 30,
            "system_check": 45,
        }.get(str(getattr(task, "kind", "")), 50)

    def _autopilot_task_resources(self, task):
        """Accounts occupied by one scheduled task, including two-account tasks."""
        resources = set()
        account_id = str(getattr(task, "account_id", "") or "")
        if account_id and account_id != "__global__":
            resources.add(account_id)

        metadata = getattr(task, "metadata", {}) or {}
        if getattr(task, "kind", "") == "managed_ai_dialog":
            peer_scheduler_id = str(metadata.get("peer_scheduler_id") or "")
            if peer_scheduler_id:
                resources.add(peer_scheduler_id)
        elif getattr(task, "kind", "") == "contact_add":
            # Mutual contacts change both accounts. Reserve the target Session too
            # so another scheduler task does not occupy a worker slot just waiting
            # on that Session's lower-level lock.
            contact_id = str(metadata.get("contact_id") or "")
            if contact_id:
                peer = next(
                    (
                        acc for acc in self.config_data.get("accounts", [])
                        if contact_queue_account_id(acc) == contact_id
                    ),
                    None,
                )
                peer_scheduler_id = scheduler_account_id(peer) if peer else ""
                if peer_scheduler_id:
                    resources.add(peer_scheduler_id)
        return resources

    def _autopilot_cooldown_range(self):
        try:
            minimum = max(0.0, min(10.0, float(self.config_data.get(
                "autopilot_session_cooldown_min_seconds", 2
            ))))
        except (TypeError, ValueError):
            minimum = 2.0
        try:
            maximum = max(0.0, min(10.0, float(self.config_data.get(
                "autopilot_session_cooldown_max_seconds", 5
            ))))
        except (TypeError, ValueError):
            maximum = 5.0
        return minimum, max(minimum, maximum)

    def _autopilot_apply_session_cooldown(self, resources):
        minimum, maximum = self._autopilot_cooldown_range()
        if maximum <= 0:
            return 0.0
        delay = random.uniform(minimum, maximum) if maximum > minimum else maximum
        until = time.time() + delay
        with self._state_lock:
            for resource in set(resources or ()):
                resource = str(resource or "")
                if resource and resource != "__global__":
                    self._autopilot_session_cooldown_until[resource] = max(
                        float(self._autopilot_session_cooldown_until.get(resource, 0) or 0),
                        until,
                    )
        return delay

    def _autopilot_resource_cooldown_remaining(self, resource, now_epoch=None):
        current = time.time() if now_epoch is None else float(now_epoch)
        resource = str(resource or "")
        with self._state_lock:
            until = float(self._autopilot_session_cooldown_until.get(resource, 0) or 0)
            if until <= current:
                self._autopilot_session_cooldown_until.pop(resource, None)
                return 0.0
        return max(0.0, until - current)

    def _autopilot_set_activity(self, resources, task=None):
        now_epoch = time.time()
        with self._state_lock:
            for resource in set(resources or ()):
                if not resource or resource == "__global__":
                    continue
                if task is None:
                    self._autopilot_account_activity.pop(resource, None)
                else:
                    self._autopilot_account_activity[resource] = {
                        "task_id": str(task.task_id),
                        "kind": str(task.kind),
                        "label": str(task.label),
                        "started_at": now_epoch,
                    }

    def _autopilot_account_runtime_status(self, scheduler_id):
        scheduler_id = str(scheduler_id or "")
        if not scheduler_id:
            return ""
        with self._state_lock:
            activity = dict(self._autopilot_account_activity.get(scheduler_id) or {})
        if activity:
            labels = {
                "session_guard": "🛡 Session Guard",
                "profile_setup": "👤 Оформление",
                "twofa": "🔐 2FA",
                "contact_add": "👥 Контакты",
                "group_join": "👥 Вступление",
                "group_discover": "🔎 Поиск групп",
                "group_read": "👀 Чтение группы",
                "managed_ai_dialog": "💬 AI-диалог",
                "presence_refresh": "🟢 Presence",
            }
            return labels.get(str(activity.get("kind", "")), "🟢 Выполняется")
        remaining = self._autopilot_resource_cooldown_remaining(scheduler_id)
        if remaining > 0:
            return f"⏳ Пауза {max(1, int(remaining + 0.999))}с"
        return ""

    def _autopilot_worker_snapshot(self):
        with self._state_lock:
            return {
                task_id: dict(meta)
                for task_id, meta in self._autopilot_running_worker_meta.items()
                if task_id in self._autopilot_running_workers
            }

    async def _autopilot_execute_worker(self, task, resources):
        state = "success"
        metric_started = time.monotonic()
        self._autopilot_set_activity(resources, task)
        self.log(
            f"▶ Планировщик: {task.label}"
            + ("" if task.account_id == "__global__" else f" [{task.metadata.get('phone') or task.account_id}]")
        )
        try:
            try:
                watchdog_seconds = max(
                    60.0,
                    min(
                        7200.0,
                        float(
                            self.config_data.get(
                                "autopilot_task_watchdog_seconds", 900
                            )
                            or 900
                        ),
                    ),
                )
            except (TypeError, ValueError):
                watchdog_seconds = 900.0
            result = await asyncio.wait_for(
                self._execute_scheduled_task(task),
                timeout=watchdog_seconds,
            )
        except asyncio.TimeoutError:
            state = "watchdog_timeout"
            self.autopilot_scheduler.mark_failed(
                task.task_id,
                f"watchdog timeout after {watchdog_seconds:g}s",
                retry_after_seconds=5 * 60,
                max_attempts=999,
            )
            self.log(
                f"⏱ Watchdog: задача «{task.label}» превысила {watchdog_seconds:g} сек и будет повторена позже."
            )
            self._notify_desktop(
                "Зависшая задача остановлена",
                f"{task.label}: превышен лимит {watchdog_seconds:g} сек. Задача сохранена для повторной попытки.",
            )
            self.audit_event(
                "autopilot_watchdog_timeout",
                details={
                    "kind": task.kind,
                    "task_id": task.task_id,
                    "timeout_seconds": watchdog_seconds,
                },
            )
        except asyncio.CancelledError:
            state = "cancelled"
            self.autopilot_scheduler.mark_failed(
                task.task_id, "cancelled", retry_after_seconds=60, max_attempts=999
            )
            raise
        except Exception as exc:
            state = "error"
            self.autopilot_scheduler.mark_failed(
                task.task_id, exc, retry_after_seconds=15 * 60, max_attempts=3
            )
            self.log(f"❌ Планировщик: {task.label}: {exc}")
        else:
            state = str(result.get("result", "success"))
            if state in {"success", "preview"}:
                self.autopilot_scheduler.mark_complete(task.task_id)
            elif state == "cancel":
                self.autopilot_scheduler.cancel(
                    task.task_id, str(result.get("error") or "cancelled")
                )
            else:
                target = (
                    result.get("retry_at")
                    or result.get("not_before")
                    or (datetime.now() + timedelta(minutes=15))
                )
                if not isinstance(target, datetime):
                    target = datetime.now() + timedelta(minutes=15)
                delay = max(1.0, (target - datetime.now()).total_seconds())
                self.autopilot_scheduler.mark_failed(
                    task.task_id,
                    result.get("error") or state,
                    retry_after_seconds=delay,
                    max_attempts=999 if state == "not_due" else 3,
                )
            self.audit_event(
                "autopilot_scheduled_task_finished",
                details={"kind": task.kind, "task_id": task.task_id, "result": state},
            )
        finally:
            self._record_operation_metric(
                task.kind,
                time.monotonic() - metric_started,
                state,
            )
            cooldown = self._autopilot_apply_session_cooldown(resources)
            self._autopilot_set_activity(resources, None)
            with self._state_lock:
                self._autopilot_running_worker_meta.pop(str(task.task_id), None)
                self._autopilot_running_workers.pop(str(task.task_id), None)
            if cooldown > 0 and resources:
                self.log(
                    f"⏳ Планировщик: локальная пауза Session {cooldown:.1f} сек после {task.label}."
                )

    async def _run_scheduler_due_tasks(self):
        """Fill every currently free worker slot without waiting for a batch to finish."""
        if not self._safe_mode_running or self._safe_mode_stop_requested:
            return 0
        if self._maintenance_mode:
            return 0
        # The direct network probe is diagnostic only: a Session with a
        # working proxy may still operate when public test hosts are blocked.
        # Per-account Telegram/proxy failures already use their own retries.
        due = self.autopilot_scheduler.due(datetime.now())
        if not due:
            return 0

        pool_limit = self._account_parallel_limit()
        running_meta = self._autopilot_worker_snapshot()
        running_count = len(running_meta)
        if running_count >= pool_limit:
            return 0

        # A bulk health check already uses the common account concurrency internally.
        # Treat it as an exclusive high-priority pool task instead of stacking other
        # Telegram work on top of the same accounts.
        health_running = any(meta.get("kind") == "health_check" for meta in running_meta.values())
        health_due = next((task for task in due if task.kind == "health_check"), None)
        if health_running:
            return 0
        if health_due is not None:
            if running_count > 0:
                # Let already-running work drain; do not start new lower-priority work.
                return 0
            running = self.autopilot_scheduler.mark_running(health_due.task_id)
            if running is None:
                return 0
            worker = asyncio.create_task(self._autopilot_execute_worker(running, set()))
            with self._state_lock:
                self._autopilot_running_workers[running.task_id] = worker
                self._autopilot_running_worker_meta[running.task_id] = {
                    "kind": running.kind,
                    "resources": set(),
                    "started_at": time.time(),
                    "label": running.label,
                }
            return 1

        busy_resources = set()
        running_kind_counts = {}
        for meta in running_meta.values():
            busy_resources.update(set(meta.get("resources") or ()))
            kind = str(meta.get("kind") or "")
            running_kind_counts[kind] = running_kind_counts.get(kind, 0) + 1

        try:
            group_join_limit = max(0, int(self.config_data.get("group_join_max_parallel", 3)))
        except (TypeError, ValueError):
            group_join_limit = 3
        try:
            group_read_limit = max(0, int(self.config_data.get("group_read_max_parallel", 3)))
        except (TypeError, ValueError):
            group_read_limit = 3

        sort_now = datetime.now()
        def sort_key(task):
            try:
                scheduled = task.scheduled_datetime()
            except ValueError:
                scheduled = datetime.min
            base_priority = self._autopilot_task_priority(task)
            try:
                aging_minutes = max(0.0, float(self.config_data.get("autopilot_priority_aging_minutes", 15)))
            except (TypeError, ValueError):
                aging_minutes = 15.0
            try:
                max_boost = max(0.0, min(30.0, float(self.config_data.get("autopilot_priority_aging_max_boost", 15))))
            except (TypeError, ValueError):
                max_boost = 15.0
            boost = 0.0
            if aging_minutes > 0 and scheduled != datetime.min:
                overdue_minutes = max(0.0, (sort_now - scheduled).total_seconds() / 60.0)
                boost = min(max_boost, (overdue_minutes / aging_minutes) * 5.0)
            return base_priority - boost, scheduled, str(task.task_id)

        due.sort(key=sort_key)
        free_slots = max(0, pool_limit - running_count)
        started = 0
        now_epoch = time.time()

        # One scheduler-state write per tick instead of one per started task.
        with self.autopilot_scheduler.batch_update():
            for task in due:
                if free_slots <= 0:
                    break
                if task.kind == "health_check":
                    continue
                if task.kind == "group_join" and group_join_limit > 0:
                    if running_kind_counts.get("group_join", 0) >= group_join_limit:
                        continue
                if task.kind == "group_discover" and group_join_limit > 0:
                    if running_kind_counts.get("group_discover", 0) >= group_join_limit:
                        continue
                if task.kind == "group_read" and group_read_limit > 0:
                    if running_kind_counts.get("group_read", 0) >= group_read_limit:
                        continue

                resources = self._autopilot_task_resources(task)
                if resources & busy_resources:
                    continue
                if any(
                    self._autopilot_resource_cooldown_remaining(resource, now_epoch) > 0
                    for resource in resources
                ):
                    continue

                running = self.autopilot_scheduler.mark_running(task.task_id)
                if running is None:
                    continue
                worker = asyncio.create_task(self._autopilot_execute_worker(running, resources))
                with self._state_lock:
                    self._autopilot_running_workers[running.task_id] = worker
                    self._autopilot_running_worker_meta[running.task_id] = {
                        "kind": running.kind,
                        "resources": set(resources),
                        "started_at": time.time(),
                        "label": running.label,
                    }
                busy_resources.update(resources)
                running_kind_counts[running.kind] = running_kind_counts.get(running.kind, 0) + 1
                free_slots -= 1
                started += 1

        return started

    async def _wait_for_autopilot_worker_or_timeout(self, timeout_seconds):
        """Wake immediately when any worker slot becomes free, otherwise on timeout/stop."""
        remaining = max(0.0, float(timeout_seconds))
        deadline = time.monotonic() + remaining
        while self._safe_mode_running and not self._safe_mode_stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            with self._state_lock:
                workers = [
                    worker for worker in self._autopilot_running_workers.values()
                    if worker is not None and not worker.done()
                ]
            if not workers:
                await asyncio.sleep(min(0.25, remaining))
                continue
            done, _pending = await asyncio.wait(
                workers,
                timeout=min(0.5, remaining),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if done:
                return True
        return False

    async def _drain_autopilot_workers(self):
        """Gracefully drain workers, then cancel anything that is still stuck."""
        try:
            timeout = max(0.0, min(300.0, float(self.config_data.get("autopilot_worker_shutdown_timeout_seconds", 30))))
        except (TypeError, ValueError):
            timeout = 30.0
        with self._state_lock:
            workers = [worker for worker in self._autopilot_running_workers.values() if worker is not None and not worker.done()]
        if workers:
            if timeout > 0:
                done, pending = await asyncio.wait(workers, timeout=timeout)
            else:
                done, pending = set(), set(workers)
            if pending:
                self.log(f"⚠️ Автопилот: {len(pending)} активных задач не завершились за {timeout:g} сек; отправлена отмена с повторной попыткой.")
                for worker in pending:
                    worker.cancel()
                await asyncio.wait(pending, timeout=5)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
        with self._state_lock:
            self._autopilot_running_workers = {task_id: worker for task_id, worker in self._autopilot_running_workers.items() if worker is not None and not worker.done()}
            self._autopilot_running_worker_meta = {task_id: meta for task_id, meta in self._autopilot_running_worker_meta.items() if task_id in self._autopilot_running_workers}
            if not self._autopilot_running_workers:
                self._autopilot_account_activity.clear()


    async def _maintain_autopilot_ai(self):
        if self._maintenance_mode:
            if self.auth._ai_responder_running:
                self.auth.stop_ai_responder(silent=True)
            return
        desired_ai_sessions = {
            str(account.get("session", ""))
            for account in self.config_data.get("accounts", [])
            if "Валид" in account.get("status", "")
            and account.get("lifecycle_stage") == "ready"
            and (
                not self.config_data.get("safe_adaptation_enabled", True)
                or account.get("adaptation_status") == "complete"
            )
        }
        if self.auth._ai_responder_running and desired_ai_sessions != self.auth._ai_responder_sessions:
            self.auth.stop_ai_responder(silent=True)
            future = self.auth._ai_responder_future
            if future and not future.done():
                try:
                    await asyncio.wait_for(asyncio.wrap_future(future), timeout=15)
                except Exception as exc:
                    self.log(f"⚠️ AI не успел полностью перезапуститься: {exc}")
        if self.config_data.get("safe_mode_auto_ai", True) and not self.auth._ai_responder_running:
            ai_started = self.auth.start_ai_responder(silent=True)
            self._safe_mode_started_ai = self._safe_mode_started_ai or bool(ai_started)

    async def _safe_process_account(self, acc):
        self.update_account_lifecycle(acc)
        stage = acc.get("lifecycle_stage")
        if stage in (
            "paused", "review", "incubation", "waiting_profile", "added",
            "twofa_password_required"
        ):
            return

        if stage == "profile_setup":
            retry_after = float(acc.get("profile_retry_after", 0) or 0)
            if retry_after > time.time():
                return
            preview_key = f"profile:{acc.get('session')}"
            if self.config_data.get("test_mode", False):
                if preview_key not in self._test_previewed_sessions:
                    self._test_previewed_sessions.add(preview_key)
                    self.log(f"🧪 [{acc.get('phone')}] Тест: профиль готов к оформлению.")
                    self.audit_event("profile_setup_preview", acc, {})
                return

            allowed, reason = self.auth.can_run_outbound(acc)
            if not allowed:
                self.log(f"⏸ [{acc.get('phone')}] Оформление пропущено: {reason}")
                return
            try:
                async with self.auth.account_client(acc) as client:
                    await self.auth._package_account(client, acc)
                self.update_account_lifecycle(acc, save=True)
            except Exception as exc:
                self.auth.save_error_status(acc, exc)
                self.log(f"❌ [{acc.get('phone')}] Ошибка автоматического оформления: {exc}")
                return

        if acc.get("lifecycle_stage") in ("ready", "waiting_2fa") or acc.get("is_packaged"):
            await self._safe_setup_2fa(acc)

    def _autopilot_account_task(self, account):
        """Return the currently scheduled account task, falling back to lifecycle state."""
        if str(account.get("session_guard_status", "")) == "risk":
            return "Session Guard: риск активных сессий"
        if account.get("outbound_pause_reason"):
            return f"Пауза: {account.get('outbound_pause_reason')}"
        scheduler_id = scheduler_account_id(account)
        task = self.autopilot_scheduler.next_task(scheduler_id) if scheduler_id else None
        if task is not None:
            return task.label
        stage = str(account.get("lifecycle_stage", ""))
        if stage == "incubation":
            return "Отлежка"
        if stage == "waiting_profile":
            return "Ожидание оформления"
        if stage == "twofa_password_required":
            return "2FA — нужен текущий пароль"
        if stage == "waiting_2fa":
            return "Ожидание установки 2FA"
        if stage == "profile_setup":
            return "Оформление профиля"
        if stage == "ready" and self.config_data.get("safe_mode_auto_ai", True):
            return "AI-автоответчик / мониторинг"
        return "Мониторинг"

    def _autopilot_account_next_after(self, account, current_task=None):
        """Human-readable task expected after the scheduled one."""
        scheduler_id = scheduler_account_id(account)
        scheduled_tasks = self.autopilot_scheduler.active_tasks(scheduler_id) if scheduler_id else []
        current_task = current_task or (scheduled_tasks[0] if scheduled_tasks else None)
        if current_task is not None:
            following = next((task for task in scheduled_tasks if task.task_id != current_task.task_id), None)
            if following is not None:
                return f"{following.label} · {self._format_schedule_datetime(following.scheduled_at)}"
        queue_id = contact_queue_account_id(account)
        queue_pending = self.contact_queue.next_pending_operation(queue_id) if queue_id else None
        plan = self.lifecycle_plan(account)
        if current_task is not None and current_task.kind == "profile_setup":
            if plan["twofa_enabled"] and not account.get("twofa_managed"):
                return "Проверка / установка 2FA"
            if queue_pending is not None and self.config_data.get("contact_queue_autorun_enabled", False):
                return "Добавление контакта"
        elif current_task is not None and current_task.kind == "twofa":
            if queue_pending is not None and self.config_data.get("contact_queue_autorun_enabled", False):
                return "Добавление контакта"
        elif current_task is not None and current_task.kind == "contact_add":
            pending_count = sum(
                1 for op in self.contact_queue.pending_for(queue_id)
                if op.status.value in {"pending", "failed"} and op.attempts < self.contact_queue.max_attempts
            ) if queue_id else 0
            if pending_count > 1:
                return "Следующее добавление контакта"
        if self.config_data.get("safe_mode_auto_ai", True) and account.get("lifecycle_stage") == "ready":
            return "AI-автоответчик / мониторинг"
        return "Мониторинг / ожидание следующего этапа"

    def _autopilot_next_global_task(self):
        """Return the earliest persisted scheduler task with account and time."""
        if not self._safe_mode_running:
            return "Автопилот выключен"
        task = self.autopilot_scheduler.next_global()
        if task is None:
            if not self.autopilot_scheduler.is_within_window(datetime.now()):
                start, _end = self.autopilot_scheduler.next_window(datetime.now())
                return f"Начало следующего рабочего окна — {self._format_schedule_datetime(start)}"
            return "Нет ожидающих задач"
        account_label = "все аккаунты" if task.account_id == "__global__" else task.metadata.get("phone") or task.account_id
        return f"{task.label} · {account_label} · {self._format_schedule_datetime(task.scheduled_at)}"

    def _format_autopilot_eta(self, account):
        scheduler_id = scheduler_account_id(account)
        task = self.autopilot_scheduler.next_task(scheduler_id) if scheduler_id else None
        if task is None:
            return "—"
        try:
            scheduled = task.scheduled_datetime()
        except ValueError:
            return "—"
        remaining = max(0.0, (scheduled - datetime.now()).total_seconds())
        if remaining <= 0:
            return "готово к запуску"
        hours = int(remaining // 3600)
        minutes = int((remaining % 3600) // 60)
        if hours:
            return f"через {hours} ч {minutes:02d} мин"
        return f"через {minutes} мин"

    def _autopilot_backlog_snapshot(self):
        now = datetime.now()
        due = self.autopilot_scheduler.due(now)
        if not due:
            return {"ready": 0, "oldest_seconds": 0.0}
        oldest_seconds = 0.0
        for task in due:
            try:
                overdue = max(0.0, (now - task.scheduled_datetime()).total_seconds())
            except ValueError:
                overdue = 0.0
            oldest_seconds = max(oldest_seconds, overdue)
        return {"ready": len(due), "oldest_seconds": oldest_seconds}

    @staticmethod
    def _format_backlog_delay(seconds):
        seconds = max(0.0, float(seconds or 0))
        if seconds < 60:
            return f"{int(seconds)}с"
        minutes = int(seconds // 60)
        if minutes < 60:
            return f"{minutes}м"
        hours = minutes // 60
        rest = minutes % 60
        return f"{hours}ч {rest:02d}м"

    def _autopilot_dashboard_refresh(self):
        win = getattr(self, "_autopilot_dashboard", None)
        if win is None or not win.winfo_exists():
            self._autopilot_dashboard_after_id = None
            return
        try:
            self._autopilot_dashboard_status_var.set(
                "🟢 АКТИВЕН" if self._safe_mode_running else "⚪ ВЫКЛЮЧЕН"
            )
            self._autopilot_dashboard_mode_var.set(
                "ТЕСТ" if self.config_data.get("test_mode", False) else "РАБОТА"
            )
            accounts = list(self.config_data.get("accounts", []))
            active = sum(1 for a in accounts if "Валид" in str(a.get("status", "")))
            paused = sum(1 for a in accounts if a.get("outbound_pause_reason"))
            queue_ops = self.contact_queue.state.operations
            success = sum(1 for op in queue_ops if op.status.value == "success")
            pending = sum(1 for op in queue_ops if op.status.value in {"pending", "failed"})
            failed = sum(1 for op in queue_ops if op.status.value == "failed")
            scheduled_tasks = self.autopilot_scheduler.active_tasks()
            running_tasks = sum(1 for task in scheduled_tasks if task.status == "running")
            pool_limit = self._account_parallel_limit()
            backlog = self._autopilot_backlog_snapshot()
            backlog_text = (
                f"Ждут: {backlog['ready']} · макс. задержка {self._format_backlog_delay(backlog['oldest_seconds'])}"
                if backlog["ready"] else "Ждут: 0"
            )
            load_stats = self._load_stats_snapshot()
            self._autopilot_dashboard_summary_var.set(
                f"Аккаунтов: {len(accounts)}  ·  Валидных: {active}  ·  На паузе: {paused}  ·  "
                f"Задач в плане: {len(scheduled_tasks)}  ·  Рабочий пул: {running_tasks}/{pool_limit}  ·  "
                f"{backlog_text}  ·  За час: {load_stats['operations_hour']} операций, "
                f"среднее {load_stats['average_seconds']:.1f}с"
            )
            self._autopilot_dashboard_next_var.set(
                f"Следующая задача: {self._autopilot_next_global_task()}"
            )
            ai_state = "активен" if self.auth._ai_responder_running else (
                "включён, ожидает готовых аккаунтов" if self.config_data.get("safe_mode_auto_ai", True) else "выключен"
            )
            managed_ai_enabled = bool(self.config_data.get("ai_managed_dialogs_enabled", False))
            managed_used, managed_limit = self.managed_ai_dialogs.total_usage(accounts) if managed_ai_enabled else (0, 0)
            managed_pairs = self.managed_ai_dialogs.active_pairs_count() if managed_ai_enabled else 0
            managed_planned = sum(
                1 for task in scheduled_tasks
                if task.kind == "managed_ai_dialog" and task.status == "scheduled"
            ) if managed_ai_enabled else 0
            managed_ai_text = (
                f"AI↔AI: {managed_used}/{managed_limit}, запланировано {managed_planned}, активных пар {managed_pairs}"
                if managed_ai_enabled else "AI↔AI: выключен"
            )
            ai_usage = self.auth.ai_router.summary()
            ai_day_usage = ai_usage.get("day", {})
            ai_month_usage = ai_usage.get("month", {})
            ai_cost_text = (
                f"AI-запросов сегодня {int(ai_day_usage.get('requests', 0) or 0)} · "
                f"месяц ~${float(ai_month_usage.get('cost_usd', 0.0) or 0.0):.4f}"
            )
            guard_enabled = bool(self.config_data.get("session_guard_enabled", True))
            guard_risk = sum(1 for a in accounts if str(a.get("session_guard_status", "")) == "risk")
            guard_protected = sum(1 for a in accounts if str(a.get("session_guard_status", "")) == "protected")
            guard_watching = sum(1 for a in accounts if str(a.get("session_guard_status", "")) in {"watching", "new", ""})
            guard_text = (
                f"Session Guard: риск {guard_risk}, защищены {guard_protected}, наблюдение {guard_watching}"
                if guard_enabled else "Session Guard: выключен"
            )
            self._autopilot_dashboard_services_var.set(
                f"Рабочее окно: {self._autopilot_window_text()}  ·  AI: {ai_state}  ·  {managed_ai_text}  ·  "
                f"{ai_cost_text}  ·  {guard_text}  ·  "
                f"Периодическая проверка базы: {'включена' if self.config_data.get('health_check_enabled', True) else 'выключена'}"
            )
            self._autopilot_dashboard_queue_var.set(
                f"Очередь контактов: {'включена' if self.config_data.get('contact_queue_autorun_enabled', False) else 'выключена'}"
                f"  ·  выполнено {success}  ·  ожидают {pending}  ·  ошибок {failed}"
                f"  ·  работает в общем окне {self._autopilot_window_text()}"
            )
            tree = self._autopilot_dashboard_tree
            rows = []
            for acc in accounts:
                queue_id = contact_queue_account_id(acc)
                if queue_id:
                    self.contact_queue.register_accounts(
                        [queue_id], {queue_id: acc.get("age_started_epoch") or acc.get("added_at") or acc.get("created_at")}
                    )
                    qinfo = self.contact_queue.account_status(queue_id)
                else:
                    qinfo = {"day": "—", "limit": "—", "used": 0, "remaining": 0, "pending": 0}
                scheduler_id = scheduler_account_id(acc)
                scheduled_task = self.autopilot_scheduler.next_task(scheduler_id) if scheduler_id else None
                task_label = scheduled_task.label if scheduled_task is not None else self._autopilot_account_task(acc)
                scheduled_at = self._format_schedule_datetime(scheduled_task.scheduled_at) if scheduled_task is not None else "—"
                next_task = self._autopilot_account_next_after(acc, scheduled_task)
                stage = self.lifecycle_label(str(acc.get("lifecycle_stage", "review")))
                queue_count = int(qinfo.get("pending", 0))
                queue_display = f"День {qinfo.get('day', '—')} · {qinfo.get('used', 0)}/{qinfo.get('limit', '—')} · ост. {queue_count}"
                runtime_status = self._autopilot_account_runtime_status(scheduler_id)
                if str(acc.get("session_guard_status", "")) == "risk": status = "🔴 Session Guard"
                elif acc.get("outbound_pause_reason"): status = "🟡 Пауза"
                elif runtime_status: status = runtime_status
                elif scheduled_task is not None and scheduled_task.status == "running": status = "🟢 Выполняется"
                elif self._safe_mode_running and scheduled_task is not None: status = "🕐 Запланировано"
                elif self._safe_mode_running: status = "🟢 Мониторинг"
                else: status = "⚪ Ожидание"
                rows.append((acc.get("phone", "—"), status, f"прошло {self.account_age_days(acc)} д. · день {self.account_day_number(acc)}", task_label, scheduled_at, next_task, stage, queue_display, self._format_autopilot_eta(acc)))
            signature = tuple(rows)
            if signature != self._autopilot_dashboard_table_signature:
                tree.delete(*tree.get_children())
                for row in rows:
                    tree.insert("", "end", values=row)
                self._autopilot_dashboard_table_signature = signature
            log_content = ""
            if hasattr(self, "log_text"):
                content = self.log_text.get("1.0", "end-1c")
                log_content = "\n".join(content.splitlines()[-80:])
            if log_content != self._autopilot_dashboard_log_signature:
                self._autopilot_dashboard_log.configure(state="normal")
                self._autopilot_dashboard_log.delete("1.0", "end")
                if log_content:
                    self._autopilot_dashboard_log.insert("end", log_content)
                self._autopilot_dashboard_log.configure(state="disabled")
                self._autopilot_dashboard_log_signature = log_content
            self._autopilot_dashboard_runtime_var.set(self._runtime_snapshot_text())
            self._autopilot_dashboard_after_id = self.after(2000, self._autopilot_dashboard_refresh)
        except tk.TclError:
            self._autopilot_dashboard = None
            self._autopilot_dashboard_after_id = None

    def open_autopilot_dashboard(self, initial_tab="monitor"):
        win = getattr(self, "_autopilot_dashboard", None)
        if win is not None:
            try:
                exists = win.winfo_exists()
            except tk.TclError:
                exists = False
            if exists:
                win.deiconify()
                win.lift()
                notebook = getattr(
                    self, "_autopilot_monitor_notebook", None
                )
                if notebook is not None:
                    try:
                        notebook.select(
                            1
                            if initial_tab == "performance"
                            else 0
                        )
                    except tk.TclError:
                        pass
                if self._autopilot_dashboard_after_id is None:
                    self._autopilot_dashboard_refresh()
                if initial_tab == "performance":
                    self._refresh_performance_analytics()
                return win

        win = self._create_toplevel()
        self._autopilot_dashboard = win
        self._performance_window = win
        self._autopilot_dashboard_table_signature = None
        self._autopilot_dashboard_log_signature = None
        win.title("🖥️ Монитор автопилота")
        self._size_dialog(
            win,
            width_ratio=0.90,
            height_ratio=0.88,
            max_width=1680,
            max_height=1040,
            min_width=1180,
            min_height=760,
        )
        self._set_adaptive_minsize(win, 1120, 650)
        win.transient(self)

        shell = ttk.Frame(win, padding=10)
        shell.pack(fill="both", expand=True)
        notebook = ttk.Notebook(shell)
        notebook.pack(fill="both", expand=True)
        self._autopilot_monitor_notebook = notebook

        monitor_root = ttk.Frame(notebook, padding=10)
        performance_root = ttk.Frame(notebook, padding=10)
        notebook.add(monitor_root, text="🖥 Монитор")
        notebook.add(performance_root, text="📈 Нагрузка")
        root = monitor_root

        top = ttk.Frame(root)
        top.pack(fill="x", pady=(0, 8))
        self._autopilot_dashboard_status_var = tk.StringVar(
            value="⚪ ВЫКЛЮЧЕН"
        )
        self._autopilot_dashboard_mode_var = tk.StringVar(
            value="РАБОТА"
        )
        ttk.Label(
            top,
            textvariable=self._autopilot_dashboard_status_var,
            font=("Segoe UI", 16, "bold"),
        ).pack(side="left")
        ttk.Label(
            top,
            textvariable=self._autopilot_dashboard_mode_var,
            style="Section.TLabel",
        ).pack(side="left", padx=14)
        ttk.Button(
            top,
            text="⏹ Остановить автопилот",
            command=lambda: self.stop_safe_automation(
                silent=True
            ),
        ).pack(side="right")
        ttk.Button(
            top,
            text="🛡 Очистить риск",
            command=self.cleanup_session_guard_risk_accounts,
        ).pack(side="right", padx=6)
        ttk.Button(
            top,
            text="⚙ Настройки",
            command=lambda: self.open_settings_hub(
                initial_tab="autopilot"
            ),
        ).pack(side="right", padx=6)

        self._autopilot_dashboard_summary_var = tk.StringVar(
            value="Загрузка состояния..."
        )
        ttk.Label(
            root,
            textvariable=self._autopilot_dashboard_summary_var,
            wraplength=1100,
        ).pack(anchor="w", pady=(0, 4))
        self._autopilot_dashboard_next_var = tk.StringVar(
            value="Следующая задача: —"
        )
        ttk.Label(
            root,
            textvariable=self._autopilot_dashboard_next_var,
            font=("Segoe UI", 11, "bold"),
            wraplength=1100,
        ).pack(anchor="w", pady=(0, 4))
        self._autopilot_dashboard_services_var = tk.StringVar(
            value="Сервисы автопилота: —"
        )
        ttk.Label(
            root,
            textvariable=self._autopilot_dashboard_services_var,
            wraplength=1100,
        ).pack(anchor="w", pady=(0, 4))
        self._autopilot_dashboard_queue_var = tk.StringVar(
            value="Очередь контактов: —"
        )
        ttk.Label(
            root,
            textvariable=self._autopilot_dashboard_queue_var,
            wraplength=1100,
        ).pack(anchor="w", pady=(0, 4))
        self._autopilot_dashboard_runtime_var = tk.StringVar(
            value=self._runtime_snapshot_text()
        )
        ttk.Label(
            root,
            textvariable=self._autopilot_dashboard_runtime_var,
            wraplength=1100,
        ).pack(anchor="w", pady=(0, 8))

        table_frame = ttk.LabelFrame(
            root,
            text="📱 Все аккаунты и их текущая/следующая задача",
            padding=8,
        )
        table_frame.pack(fill="both", expand=True)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(
            table_frame,
            columns=(
                "account", "status", "age", "task",
                "scheduled", "next_task", "stage",
                "queue", "eta",
            ),
            show="headings",
        )
        self._autopilot_dashboard_tree = tree
        for col, title, width_value in (
            ("account", "Аккаунт", 135),
            ("status", "Статус", 125),
            ("age", "Возраст", 175),
            ("task", "Текущая задача", 230),
            ("scheduled", "Запланировано", 130),
            ("next_task", "Следующая задача", 240),
            ("stage", "Этап", 130),
            ("queue", "Контакты", 170),
            ("eta", "До запуска", 130),
        ):
            tree.heading(col, text=title)
            tree.column(
                col, width=width_value, minwidth=90
            )
        sy = ttk.Scrollbar(
            table_frame,
            orient="vertical",
            command=tree.yview,
        )
        sx = ttk.Scrollbar(
            table_frame,
            orient="horizontal",
            command=tree.xview,
        )
        tree.configure(
            yscrollcommand=sy.set,
            xscrollcommand=sx.set,
        )
        tree.grid(row=0, column=0, sticky="nsew")
        sy.grid(row=0, column=1, sticky="ns")
        sx.grid(row=1, column=0, sticky="ew")

        log_frame = ttk.LabelFrame(
            root,
            text="📋 Последние события",
            padding=8,
        )
        log_frame.pack(
            fill="both", expand=False, pady=(8, 0)
        )
        self._autopilot_dashboard_log = (
            self._create_themed_text(
                log_frame,
                height=9,
                wrap="word",
                state="disabled",
            )
        )
        self._autopilot_dashboard_log.pack(
            fill="both", expand=True
        )

        # Integrated performance page.
        perf_top = ttk.Frame(performance_root)
        perf_top.pack(fill="x", pady=(0, 8))
        self._performance_summary_var = tk.StringVar(
            value=(
                "Статистика нагрузки появится после первых операций Автопилота. "
                "Здесь будут скорость, ошибки и загрузка proxy."
            )
        )
        ttk.Label(
            perf_top,
            textvariable=self._performance_summary_var,
            style="Section.TLabel",
        ).pack(side="left", fill="x", expand=True)
        self._performance_hours_var = tk.StringVar(
            value="24"
        )
        ttk.Label(
            perf_top, text="Период, ч:"
        ).pack(side="left", padx=(10, 4))
        perf_combo = ttk.Combobox(
            perf_top,
            textvariable=self._performance_hours_var,
            values=("1", "6", "24", "72", "168"),
            width=6,
            state="readonly",
        )
        perf_combo.pack(side="left")
        ttk.Button(
            perf_top,
            text="Обновить",
            command=self._refresh_performance_analytics,
        ).pack(side="left", padx=(8, 0))

        perf_notebook = ttk.Notebook(performance_root)
        perf_notebook.pack(fill="both", expand=True)
        tasks_frame = ttk.Frame(
            perf_notebook, padding=8
        )
        proxies_frame = ttk.Frame(
            perf_notebook, padding=8
        )
        perf_notebook.add(
            tasks_frame, text="Операции"
        )
        perf_notebook.add(
            proxies_frame, text="Proxy"
        )

        task_tree = ttk.Treeview(
            tasks_frame,
            columns=(
                "kind", "count", "success", "avg",
                "p95", "max", "errors",
            ),
            show="headings",
        )
        for col, title, width_value in (
            ("kind", "Операция", 250),
            ("count", "Кол-во", 75),
            ("success", "Успех", 75),
            ("avg", "Среднее, с", 90),
            ("p95", "P95, с", 80),
            ("max", "Макс., с", 80),
            ("errors", "Ошибки", 70),
        ):
            task_tree.heading(col, text=title)
            task_tree.column(
                col, width=width_value, minwidth=60
            )
        task_tree.pack(fill="both", expand=True)
        self._performance_task_tree = task_tree

        proxy_tree = ttk.Treeview(
            proxies_frame,
            columns=(
                "name", "assigned", "active",
                "status", "latency", "ip",
            ),
            show="headings",
        )
        for col, title, width_value in (
            ("name", "Proxy", 230),
            ("assigned", "Аккаунтов", 80),
            ("active", "Активно", 80),
            ("status", "Статус", 150),
            ("latency", "Ping, ms", 80),
            ("ip", "Последний IP", 150),
        ):
            proxy_tree.heading(col, text=title)
            proxy_tree.column(
                col, width=width_value, minwidth=60
            )
        proxy_tree.pack(fill="both", expand=True)
        self._performance_proxy_tree = proxy_tree

        def notebook_changed(_event=None):
            try:
                selected = notebook.index(
                    notebook.select()
                )
            except tk.TclError:
                return
            if selected == 1:
                self._refresh_performance_analytics()

        notebook.bind(
            "<<NotebookTabChanged>>",
            notebook_changed,
            add="+",
        )
        perf_combo.bind(
            "<<ComboboxSelected>>",
            lambda _event: self._refresh_performance_analytics(),
        )

        def close_dashboard():
            if self._autopilot_dashboard_after_id is not None:
                try:
                    self.after_cancel(
                        self._autopilot_dashboard_after_id
                    )
                except Exception:
                    pass
                self._autopilot_dashboard_after_id = None
            if self._performance_after_id is not None:
                try:
                    self.after_cancel(
                        self._performance_after_id
                    )
                except Exception:
                    pass
                self._performance_after_id = None
            try:
                win.withdraw()
            except tk.TclError:
                self._autopilot_dashboard = None
                self._performance_window = None

        win.protocol(
            "WM_DELETE_WINDOW",
            close_dashboard,
        )
        try:
            notebook.select(
                1 if initial_tab == "performance" else 0
            )
        except tk.TclError:
            pass

        self._autopilot_dashboard_refresh()
        # Prepare the load tab even before the user opens it, so it never looks empty.
        self.after(80, self._refresh_performance_analytics)
        return win

    def _update_autorun_ui(self):
        if not hasattr(self, "autorun_toggle_button"):
            self._refresh_tray_state()
            return
        if self._cleanup_pause_active:
            self.autorun_toggle_button.configure(
                text="⏳ АВТОПИЛОТ НА ПАУЗЕ: ОЧИСТКА",
                state="disabled"
            )
            self.safe_mode_var.set("Автопилот: пауза на обслуживание")
        elif self._export_pause_active:
            self.autorun_toggle_button.configure(
                text="⏳ АВТОПИЛОТ НА ПАУЗЕ: ЭКСПОРТ",
                state="disabled"
            )
            self.safe_mode_var.set("Автопилот: пауза на экспорт")
        elif self._safe_mode_running and self._safe_mode_stop_requested:
            self.autorun_toggle_button.configure(
                text="⏳ АВТОПИЛОТ ОСТАНАВЛИВАЕТСЯ...",
                state="disabled"
            )
            self.safe_mode_var.set("Автопилот: останавливается")
        elif self._safe_mode_running:
            if getattr(self, "_autopilot_dashboard", None) is None and not self._closing:
                self.after(0, self.open_autopilot_dashboard)
            self.autorun_toggle_button.configure(
                text="⏹ ОСТАНОВИТЬ АВТОПИЛОТ",
                state="normal"
            )
            mode_name = "ТЕСТ" if self.config_data.get("test_mode", False) else "РАБОТА"
            self.safe_mode_var.set(f"Автопилот: {mode_name.lower()}")
        else:
            self.autorun_toggle_button.configure(
                text="🚀 ЗАПУСТИТЬ АВТОПИЛОТ",
                state="normal"
            )
            self.safe_mode_var.set("Автопилот: выключен")
        self._refresh_tray_state()

    def _set_autopilot_desired_running(self, enabled):
        enabled = bool(enabled)
        if bool(self.config_data.get("autopilot_desired_running", False)) == enabled:
            return
        self.config_data["autopilot_desired_running"] = enabled
        try:
            self.persist_config(create_snapshot=False)
        except Exception as exc:
            try:
                self.log(f"⚠️ Не удалось сохранить состояние Автопилота: {exc}")
            except Exception:
                pass

    def _schedule_autopilot_resume_after_startup(self):
        if self._closing:
            return
        if not bool(self.config_data.get("autopilot_resume_after_restart", True)):
            return
        if not bool(self.config_data.get("autopilot_desired_running", False)):
            return
        if not self.config_data.get("accounts", []):
            return
        try:
            delay = max(0.0, min(600.0, float(
                self.config_data.get("autopilot_startup_delay_seconds", 20)
            )))
        except (TypeError, ValueError):
            delay = 20.0
        if self._autopilot_startup_resume_after_id is not None:
            try:
                self.after_cancel(self._autopilot_startup_resume_after_id)
            except Exception:
                pass
        self._autopilot_startup_resume_attempts = 0
        self._autopilot_startup_resume_after_id = self.after(
            max(1, int(delay * 1000)),
            self._attempt_autopilot_startup_resume,
        )
        self.log(
            f"⏳ Автопилот был включён до перезапуска. Автовосстановление через {delay:g} сек."
        )

    def _attempt_autopilot_startup_resume(self):
        self._autopilot_startup_resume_after_id = None
        if self._closing or self._safe_mode_running:
            return
        if not bool(self.config_data.get("autopilot_resume_after_restart", True)):
            return
        if not bool(self.config_data.get("autopilot_desired_running", False)):
            return
        if not self.config_data.get("accounts", []):
            return

        blocking = self._blocking_maintenance_task()
        if self._cleanup_pause_active or self._export_pause_active or blocking:
            self._autopilot_startup_resume_attempts += 1
            # Keep startup recovery quiet and bounded while maintenance is active.
            if self._autopilot_startup_resume_attempts <= 120 and not self._closing:
                self._autopilot_startup_resume_after_id = self.after(
                    5000, self._attempt_autopilot_startup_resume
                )
            return

        started = self.start_safe_automation(
            silent=True,
            skip_initial_health_check=False,
            persist_desired=False,
        )
        if started:
            self.log("▶ Автопилот автоматически восстановлен после перезапуска программы.")
            return

        self._autopilot_startup_resume_attempts += 1
        if self._autopilot_startup_resume_attempts <= 40 and not self._closing:
            self._autopilot_startup_resume_after_id = self.after(
                15000, self._attempt_autopilot_startup_resume
            )

    def _pending_update_packages(self):
        update_dir = BASE_DIR / "UPDATE"
        if not update_dir.is_dir():
            return []
        return sorted(
            [
                path
                for path in update_dir.glob("*.zip")
                if path.is_file()
            ],
            key=lambda path: path.stat().st_mtime,
        )

    def _launch_restart_helper(self):
        helper = BASE_DIR / "restart_helper.pyw"
        if not helper.is_file():
            raise FileNotFoundError("restart_helper.pyw не найден")
        pythonw = Path(sys.executable)
        kwargs = {
            "cwd": str(BASE_DIR),
            "close_fds": True,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            )
        subprocess.Popen([str(pythonw), str(helper)], **kwargs)

    def prepare_graceful_update_restart(self):
        if self._graceful_update_running:
            return messagebox.showinfo(
                "Обновление",
                "Подготовка к обновлению уже выполняется.",
                parent=self,
            )

        packages = self._pending_update_packages()
        if not packages:
            return messagebox.showinfo(
                "Обновление",
                "В папке UPDATE сейчас нет update-ZIP.\n\n"
                "Сначала положите туда нужное обновление, не распаковывая архив.",
                parent=self,
            )

        package_names = "\n".join(path.name for path in packages[:8])
        if len(packages) > 8:
            package_names += f"\n… ещё {len(packages) - 8}"

        if not messagebox.askyesno(
            "Безопасное обновление",
            "Будут выполнены следующие шаги:\n\n"
            "1. Новые задачи временно перестанут запускаться.\n"
            "2. Текущим операциям дадим завершиться.\n"
            "3. Будет создан снимок состояния.\n"
            "4. Программа полностью закроется.\n"
            "5. Launcher применит update-ZIP и снова откроет программу.\n\n"
            f"Пакеты в UPDATE:\n{package_names}\n\nПродолжить?",
            parent=self,
        ):
            return

        self._graceful_update_running = True
        previous_maintenance = bool(self._maintenance_mode)
        self._maintenance_mode = True
        self._update_maintenance_ui()
        self.log("🧩 Подготовка к безопасному обновлению: новые задачи остановлены.")

        async def prepare():
            try:
                # Keep desired-running=true when Autopilot was active so 15.61+
                # can restore it after Launcher starts the new version.
                if self._safe_mode_running:
                    self.stop_safe_automation(
                        silent=True,
                        persist_desired=False,
                    )

                try:
                    timeout = max(
                        10.0,
                        min(
                            300.0,
                            float(
                                self.config_data.get(
                                    "graceful_update_wait_seconds", 60
                                )
                                or 60
                            ),
                        ),
                    )
                except (TypeError, ValueError):
                    timeout = 60.0

                safe_future = self._safe_mode_future
                if safe_future and not safe_future.done():
                    try:
                        await asyncio.wait_for(
                            asyncio.wrap_future(safe_future),
                            timeout=timeout,
                        )
                    except asyncio.TimeoutError:
                        self.log(
                            f"⚠️ Автопилот не завершился за {timeout:g} сек. "
                            "Оставшиеся задачи будут обработаны обычным безопасным закрытием."
                        )
                    except Exception:
                        pass

                await asyncio.to_thread(
                    self._create_state_snapshot,
                    "before_update",
                    True,
                )

                def finish():
                    try:
                        self.persist_config(create_snapshot=True)
                        self._launch_restart_helper()
                    except Exception as exc:
                        self._graceful_update_running = False
                        self._maintenance_mode = previous_maintenance
                        self._update_maintenance_ui()
                        self.log(f"❌ Не удалось подготовить перезапуск: {exc}")
                        return messagebox.showerror(
                            "Обновление",
                            f"Не удалось запустить безопасный перезапуск:\n\n{exc}",
                            parent=self,
                        )

                    self.log("✅ Состояние сохранено. Закрываю программу для применения обновления…")
                    self.on_close(force_exit=True)

                if not self._closing:
                    self.after(0, finish)
            except Exception as exc:
                error_text = str(exc)

                def failed():
                    self._graceful_update_running = False
                    self._maintenance_mode = previous_maintenance
                    self._update_maintenance_ui()
                    self.log(f"❌ Подготовка обновления завершилась ошибкой: {error_text}")
                    messagebox.showerror(
                        "Обновление",
                        error_text,
                        parent=self,
                    )
                if not self._closing:
                    self.after(0, failed)

        future = bg_worker.submit(prepare())
        self._track_background_future("_graceful_update", future)

    def _windows_startup_cmd_path(self):
        if sys.platform != "win32":
            return None
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return None
        return (
            Path(appdata)
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
            / "TelegramAccountManager.cmd"
        )

    def _sync_windows_autostart_setting(self, enabled):
        path = self._windows_startup_cmd_path()
        if path is None:
            return False
        try:
            if not enabled:
                path.unlink(missing_ok=True)
                return True

            pythonw = Path(sys.executable)
            launcher = BASE_DIR / "launcher.pyw"
            path.parent.mkdir(parents=True, exist_ok=True)
            content = (
                "@echo off\r\n"
                f'cd /d "{BASE_DIR}"\r\n'
                f'start "" "{pythonw}" "{launcher}"\r\n'
            )
            tmp = path.with_suffix(".tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError as exc:
            self.log(f"⚠️ Не удалось изменить автозапуск Windows: {exc}")
            return False

    def _repair_windows_autostart_if_needed(self):
        if self._closing:
            return
        if bool(self.config_data.get("windows_autostart_enabled", False)):
            self._sync_windows_autostart_setting(True)

    def _state_snapshot_interval_ms(self):
        try:
            hours = max(
                1,
                min(
                    168,
                    int(float(self.config_data.get("state_snapshot_interval_hours", 6) or 6)),
                ),
            )
        except (TypeError, ValueError):
            hours = 6
        return hours * 60 * 60 * 1000

    def _reschedule_state_snapshot(self, initial=False):
        if self._state_snapshot_after_id is not None:
            try:
                self.after_cancel(self._state_snapshot_after_id)
            except Exception:
                pass
            self._state_snapshot_after_id = None

        if self._closing or not bool(
            self.config_data.get("state_snapshots_enabled", True)
        ):
            return

        delay = 90_000 if initial else self._state_snapshot_interval_ms()
        self._state_snapshot_after_id = self.after(
            delay,
            self._state_snapshot_tick,
        )

    def _create_state_snapshot(self, reason="manual", silent=False):
        try:
            retention = max(
                2,
                min(
                    50,
                    int(
                        float(
                            self.config_data.get(
                                "state_snapshot_retention_count", 10
                            )
                            or 10
                        )
                    ),
                ),
            )
        except (TypeError, ValueError):
            retention = 10

        try:
            self.persist_config(create_snapshot=False)
            path = self.state_snapshot_manager.create_snapshot(
                reason=reason,
                retention=retention,
            )
            if not silent:
                self.log(f"🧩 Снимок состояния создан: {path.name}")
            return path
        except Exception as exc:
            self.log(f"⚠️ Не удалось создать снимок состояния: {exc}")
            return None

    def _state_snapshot_tick(self):
        self._state_snapshot_after_id = None
        if self._closing:
            return
        self._create_state_snapshot("automatic", silent=True)
        self._reschedule_state_snapshot(initial=False)

    def open_state_snapshots(self):
        snapshots = self.state_snapshot_manager.list_snapshots()
        win = self._create_toplevel()
        win.title("Снимки состояния")
        self._size_dialog(
            win,
            width_ratio=0.68,
            height_ratio=0.66,
            max_width=980,
            max_height=760,
            min_width=660,
            min_height=460,
        )

        ttk.Label(
            win,
            text=(
                "Снимки содержат настройки и очереди программы, но не копируют Session. "
                "Для полного восстановления Session используйте обычные резервные копии."
            ),
            wraplength=900,
        ).pack(fill="x", padx=12, pady=(12, 8))

        frame = ttk.Frame(win, padding=(12, 0, 12, 8))
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(
            frame,
            columns=("file", "date", "size"),
            show="headings",
            selectmode="browse",
        )
        tree.heading("file", text="Файл")
        tree.heading("date", text="Дата")
        tree.heading("size", text="Размер")
        tree.column("file", width=520)
        tree.column("date", width=160)
        tree.column("size", width=100)
        tree.pack(fill="both", expand=True)

        by_iid = {}
        for index, path in enumerate(snapshots):
            iid = f"snap-{index}"
            by_iid[iid] = path
            stat = path.stat()
            tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    path.name,
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                    self._format_storage_size(stat.st_size),
                ),
            )

        buttons = ttk.Frame(win, padding=(12, 0, 12, 12))
        buttons.pack(fill="x")

        def create_now():
            path = self._create_state_snapshot("manual", silent=False)
            if path:
                win.destroy()
                self.open_state_snapshots()

        def restore_selected():
            selection = tree.selection()
            if not selection:
                return
            path = by_iid.get(selection[0])
            if path is None:
                return
            if not messagebox.askyesno(
                "Восстановить состояние",
                "Настройки и очереди из выбранного снимка будут восстановлены при следующем запуске.\n\n"
                "Session-файлы не меняются. Продолжить?",
                parent=win,
            ):
                return
            self.state_snapshot_manager.schedule_restore(path)
            messagebox.showinfo(
                "Восстановление подготовлено",
                "Полностью закройте программу и откройте её обычным ярлыком. "
                "Launcher применит снимок до запуска приложения.",
                parent=win,
            )

        ttk.Button(buttons, text="Создать сейчас", command=create_now).pack(side="left")
        ttk.Button(
            buttons, text="Восстановить при следующем запуске", command=restore_selected
        ).pack(side="left", padx=8)
        ttk.Button(buttons, text="Закрыть", command=win.destroy).pack(side="right")

    def _record_operation_metric(self, kind, duration, state):
        record = {
            "finished_at": time.time(),
            "kind": str(kind or ""),
            "duration": max(0.0, float(duration or 0)),
            "state": str(state or ""),
        }
        self._operation_metrics.append(record)
        try:
            self.runtime_metrics_store.append(record)
        except Exception:
            pass

    @staticmethod
    def _metric_kind_label(kind):
        return {
            "health_check": "Проверка здоровья",
            "proxy_health_check": "Проверка proxy",
            "system_check": "Самопроверка",
            "session_guard": "Session Guard",
            "profile_setup": "Оформление профиля",
            "twofa": "2FA",
            "contact_add": "Контакты",
            "group_join": "Вступление в группы",
            "group_discover": "Поиск групп",
            "group_read": "Чтение групп",
            "managed_ai_dialog": "AI-диалоги",
            "presence_refresh": "Presence",
        }.get(str(kind or ""), str(kind or "Другое"))

    def _performance_proxy_rows(self):
        rows = []
        for proxy in self.config_data.get("proxies", []):
            proxy_id = str(proxy.get("id", "") or "")
            assigned = len(self.proxy_assigned_accounts(proxy_id)) if proxy_id else 0
            capacity = self.auth.proxy_capacity_snapshot(proxy_id) if proxy_id else {"active": 0}
            rows.append({
                "name": str(proxy.get("name") or proxy.get("host") or proxy_id or "Proxy"),
                "assigned": assigned,
                "active": int(capacity.get("active", 0) or 0),
                "max_parallel": int(proxy.get("max_parallel", 1) or 1),
                "latency": proxy.get("last_latency_ms", 0) or 0,
                "status": str(proxy.get("status", "") or "—"),
                "ip": str(proxy.get("last_ip", "") or "—"),
            })
        rows.sort(key=lambda item: (-item["active"], -item["assigned"], item["name"].casefold()))
        return rows

    def _refresh_performance_analytics(self):
        # A manual refresh or tab switch must replace the previous timer,
        # otherwise every click creates another 3-second refresh loop.
        pending = self._performance_after_id
        self._performance_after_id = None
        if pending is not None:
            try:
                self.after_cancel(pending)
            except tk.TclError:
                pass
        win = self._performance_window
        if win is None:
            return
        try:
            if not win.winfo_exists():
                return
        except tk.TclError:
            return

        try:
            hours = max(1, int(self._performance_hours_var.get() or 24))
        except (TypeError, ValueError):
            hours = 24

        try:
            aggregate = self.runtime_metrics_store.aggregate(hours=hours)
            live = self._load_stats_snapshot()
            proxy_rows = self._performance_proxy_rows()
        except Exception as exc:
            try:
                self._performance_summary_var.set(
                    f"Не удалось прочитать статистику нагрузки: {type(exc).__name__}: {exc}"
                )
            except tk.TclError:
                pass
            self.log(f"⚠️ Статистика нагрузки: {exc}")
            return

        if aggregate.get("total", 0):
            summary = (
                f"Период: {hours}ч · операций {aggregate['total']} · "
                f"сейчас {live['running']} · в очереди {live['backlog']} · "
                f"ошибок за последний час {live['errors_hour']}"
            )
        else:
            summary = (
                f"Период: {hours}ч · операций пока нет. "
                "Статистика появится после первых выполненных задач Автопилота."
            )
        self._performance_summary_var.set(summary)

        tree = self._performance_task_tree
        for iid in tree.get_children():
            tree.delete(iid)
        rows = list(aggregate.get("rows", []))
        if rows:
            for index, item in enumerate(rows):
                tree.insert(
                    "", "end", iid=f"task-{index}",
                    values=(
                        self._metric_kind_label(item["kind"]),
                        item["total"],
                        f"{item['success_rate']:.0f}%",
                        f"{item['average_seconds']:.1f}",
                        f"{item['p95_seconds']:.1f}",
                        f"{item['max_seconds']:.1f}",
                        item["errors"],
                    ),
                )
        else:
            tree.insert(
                "", "end", iid="task-empty",
                values=(
                    "Пока нет выполненных операций", "—", "—", "—", "—", "—", "—"
                ),
            )

        proxy_tree = self._performance_proxy_tree
        for iid in proxy_tree.get_children():
            proxy_tree.delete(iid)
        if proxy_rows:
            for index, item in enumerate(proxy_rows):
                proxy_tree.insert(
                    "", "end", iid=f"proxy-{index}",
                    values=(
                        item["name"], item["assigned"],
                        f"{item['active']}/{item['max_parallel']}",
                        item["status"], f"{item['latency']}", item["ip"],
                    ),
                )
        else:
            proxy_tree.insert(
                "", "end", iid="proxy-empty",
                values=("Proxy пока не добавлены", "—", "—", "—", "—", "—"),
            )

        try:
            selected = self._autopilot_monitor_notebook.index(
                self._autopilot_monitor_notebook.select()
            )
        except (AttributeError, tk.TclError):
            selected = 0
        if selected == 1 and not self._closing:
            self._performance_after_id = self.after(
                3000, self._refresh_performance_analytics
            )

    def open_performance_analytics(self):
        """Performance analytics is a tab in the Autopilot monitor."""
        return self.open_autopilot_dashboard(initial_tab="performance")

    def _load_stats_snapshot(self):
        cutoff = time.time() - 3600
        recent = [
            item
            for item in list(self._operation_metrics)
            if float(item.get("finished_at", 0) or 0) >= cutoff
        ]
        durations = [float(item.get("duration", 0) or 0) for item in recent]
        errors = sum(
            1
            for item in recent
            if item.get("state") not in {"success", "preview", "not_due"}
        )
        backlog = self._autopilot_backlog_snapshot()
        with self._state_lock:
            running = sum(
                1
                for worker in self._autopilot_running_workers.values()
                if worker is not None and not worker.done()
            )
        return {
            "operations_hour": len(recent),
            "average_seconds": (
                sum(durations) / len(durations) if durations else 0.0
            ),
            "errors_hour": errors,
            "running": running,
            "backlog": int(backlog.get("ready", 0) or 0),
            "oldest_backlog_seconds": float(
                backlog.get("oldest_seconds", 0) or 0
            ),
        }

    @staticmethod
    def _infer_notification_level(title, message):
        text = f"{title} {message}".casefold()
        if any(word in text for word in ("ошиб", "остановлен", "нет соедин", "завис", "критич")):
            return "error"
        if any(word in text for word in ("предуп", "недоступ", "flood", "огранич")):
            return "warning"
        return "info"

    def _refresh_notification_badge(self):
        if hasattr(self, "notification_button_var"):
            try:
                unread = self.notification_history.unread_count()
            except Exception:
                unread = 0
            self.notification_button_var.set(f"🔔{unread}")

    def _notify_desktop(self, title, message, level=None):
        level = str(level or self._infer_notification_level(title, message)).lower()
        if level not in NOTIFICATION_LEVELS:
            level = "info"
        try:
            self.notification_history.add(title, message, level)
            if not self._closing:
                self.after(0, self._refresh_notification_badge)
        except Exception:
            pass

        if not bool(self.config_data.get("desktop_notifications_enabled", True)):
            return
        minimum = str(self.config_data.get("desktop_notification_min_level", "info") or "info").lower()
        if NOTIFICATION_LEVELS.get(level, 0) < NOTIFICATION_LEVELS.get(minimum, 0):
            return
        try:
            if not self._ensure_tray_icon(): return
            icon = self._tray_icon
            if icon is None: return
            threading.Thread(
                target=lambda: icon.notify(str(message)[:240], str(title)[:64]),
                name="tam-notify", daemon=True,
            ).start()
        except Exception:
            pass

    def open_notification_center(self):
        old = self._notification_window
        if old is not None:
            try:
                if old.winfo_exists():
                    old.deiconify()
                    old.lift()
                    return
            except tk.TclError:
                pass

        win = self._create_toplevel()
        self._notification_window = win
        win.title("Уведомления")
        win.resizable(True, True)

        width, height = 500, 390
        try:
            root_x = int(self.winfo_rootx())
            root_y = int(self.winfo_rooty())
            root_w = max(width, int(self.winfo_width()))
            x = root_x + root_w - width - 20
            y = root_y + 68
            win.geometry(self._format_geometry(width, height, x, y))
            self._set_adaptive_minsize(win, 400, 300)
            self._install_monitor_fit(
                win, min_width=400, min_height=300
            )
            self._fit_window_to_current_monitor(win)
        except tk.TclError:
            self._size_dialog(
                win,
                width_ratio=0.40,
                height_ratio=0.48,
                max_width=520,
                max_height=440,
                min_width=400,
                min_height=300,
            )

        top = ttk.Frame(win, padding=(10, 9))
        top.pack(fill="x")
        ttk.Label(
            top,
            text="🔔 Уведомления",
            style="Section.TLabel",
        ).pack(side="left")

        filter_var = tk.StringVar(value="all")
        unread_var = tk.BooleanVar(value=False)
        ttk.Combobox(
            top,
            textvariable=filter_var,
            values=("all", "info", "warning", "error"),
            state="readonly",
            width=9,
        ).pack(side="right")
        ttk.Checkbutton(
            top,
            text="Новые",
            variable=unread_var,
        ).pack(side="right", padx=(0, 7))

        frame = ttk.Frame(win, padding=(10, 0, 10, 6))
        frame.pack(fill="both", expand=True)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        tree = ttk.Treeview(
            frame,
            columns=("time", "level", "title"),
            show="headings",
            height=8,
        )
        for col, title, width_value in (
            ("time", "Время", 75),
            ("level", "", 45),
            ("title", "Событие", 310),
        ):
            tree.heading(col, text=title)
            tree.column(
                col, width=width_value, minwidth=40
            )
        scroll = ttk.Scrollbar(
            frame, orient="vertical", command=tree.yview
        )
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        detail_var = tk.StringVar(
            value="Выберите уведомление."
        )
        ttk.Label(
            win,
            textvariable=detail_var,
            wraplength=470,
            padding=(10, 5),
        ).pack(fill="x")

        payload = {}
        icons = {
            "info": "🔵",
            "warning": "🟡",
            "error": "🔴",
        }

        def refresh(*_args):
            payload.clear()
            for iid in tree.get_children():
                tree.delete(iid)
            items = self.notification_history.list(
                level=filter_var.get(),
                unread_only=unread_var.get(),
                limit=60,
            )
            for idx, item in enumerate(items):
                stamp = time.strftime(
                    "%H:%M",
                    time.localtime(
                        float(item.get("created_at", 0) or 0)
                    ),
                )
                level = str(
                    item.get("level", "info") or "info"
                )
                iid = f"notify-{idx}"
                payload[iid] = item
                tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(
                        stamp,
                        icons.get(level, "⚪"),
                        item.get("title", ""),
                    ),
                )
            self._refresh_notification_badge()

        def show_detail(_event=None):
            selection = tree.selection()
            if not selection:
                detail_var.set("Выберите уведомление.")
                return
            item = payload.get(selection[0], {})
            detail_var.set(
                (
                    f"{item.get('title', '')}\n"
                    f"{item.get('message', '')}"
                ).strip()
            )

        def mark_read():
            self.notification_history.mark_all_read()
            refresh()

        def clear():
            if messagebox.askyesno(
                "Уведомления",
                "Очистить историю уведомлений?",
                parent=win,
            ):
                self.notification_history.clear()
                refresh()

        tree.bind(
            "<<TreeviewSelect>>",
            show_detail,
        )
        filter_var.trace_add(
            "write", lambda *_: refresh()
        )
        unread_var.trace_add(
            "write", lambda *_: refresh()
        )

        buttons = ttk.Frame(
            win, padding=(10, 2, 10, 10)
        )
        buttons.pack(fill="x")
        ttk.Button(
            buttons,
            text="✓ Прочитано",
            command=mark_read,
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Очистить",
            command=clear,
        ).pack(side="left", padx=6)
        ttk.Button(
            buttons,
            text="Закрыть",
            command=win.destroy,
        ).pack(side="right")

        def close():
            self._notification_window = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", close)
        refresh()

    def _update_center_rows(self):
        rows=[]
        for path in sorted(ensure_update_dir(BASE_DIR).glob("*.zip"),key=lambda p:p.stat().st_mtime):
            rows.append(("Ожидает установки",path.name,time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(path.stat().st_mtime))))
        for item in read_update_history(BASE_DIR,limit=100):
            stamp=time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(int(item.get("timestamp",0) or 0)))
            if item.get("action")=="rollback": label=f"Откат {item.get('from_version','?')} → {item.get('to_version','?')}"
            else: label=f"Обновление {item.get('from_version','?')} → {item.get('to_version','?')}"
            rows.append(("История",label,stamp))
        return rows

    def open_update_center(self):
        """Update management is now a Settings section."""
        return self.open_settings_hub(initial_tab="updates")

    @staticmethod
    def _probe_system_connectivity():
        """Probe several destinations; inability to contact them is inconclusive.

        Corporate firewalls, proxy-only setups and DNS filtering can block
        direct probes while Telegram works through its assigned proxy.  A
        failed direct probe must never pause every Session in the pool.
        """
        errors = []
        definitely_offline = False
        for host, port in (
            ("api.telegram.org", 443),
            ("www.cloudflare.com", 443),
            ("1.1.1.1", 443),
        ):
            try:
                with socket.create_connection((host, port), timeout=2.0):
                    return True, ""
            except OSError as exc:
                errors.append(f"{host}: {type(exc).__name__}")
                if host == "1.1.1.1" and (
                    exc.errno in (errno.ENETDOWN, errno.ENETUNREACH)
                    or getattr(exc, "winerror", None) in (10050, 10051)
                ):
                    definitely_offline = True
        return (False if definitely_offline else None), "; ".join(errors)

    def _reschedule_connectivity_watch(self, initial=False):
        if self._connectivity_after_id is not None:
            try:
                self.after_cancel(self._connectivity_after_id)
            except Exception:
                pass
            self._connectivity_after_id = None
        if self._closing or not bool(
            self.config_data.get("connectivity_watch_enabled", True)
        ):
            self._network_online = True
            return
        try:
            seconds = max(
                10,
                min(
                    600,
                    int(
                        float(
                            self.config_data.get(
                                "connectivity_watch_interval_seconds", 30
                            )
                            or 30
                        )
                    ),
                ),
            )
        except (TypeError, ValueError):
            seconds = 30
        delay = 2000 if initial else seconds * 1000
        self._connectivity_after_id = self.after(delay, self._connectivity_tick)

    def _connectivity_tick(self):
        self._connectivity_after_id = None
        if self._closing:
            return
        if self._connectivity_check_running:
            self._reschedule_connectivity_watch(initial=False)
            return
        self._connectivity_check_running = True

        async def _task():
            try:
                online, error = await asyncio.to_thread(self._probe_system_connectivity)
            except Exception as exc:
                online, error = False, str(exc)

            def finish():
                self._connectivity_check_running = False
                previous = bool(self._network_online)
                # None means only that the direct test endpoints are blocked.
                # Preserve last known state and avoid false outage alerts.
                if online is None:
                    self._network_last_error = str(error or "")
                    self._reschedule_connectivity_watch(initial=False)
                    return
                self._network_online = bool(online)
                self._network_last_error = str(error or "")
                if previous != self._network_online:
                    self._network_last_change_at = time.time()
                    if self._network_online:
                        self.log("🌐 Прямое контрольное соединение восстановлено.")
                        self._notify_desktop(
                            "Соединение восстановлено",
                            "Контрольное соединение снова доступно. Запланированные задачи продолжают работать.",
                        )
                    else:
                        self.log("⚠️ Прямое контрольное соединение недоступно. Маршруты через proxy проверяются отдельно.")
                        self._notify_desktop(
                            "Нет соединения",
                            "Прямой маршрут недоступен. Задачи через назначенные proxy продолжают выполняться со своими повторами.",
                        )
                self._refresh_problem_button()
                self._refresh_tray_state()
                self._reschedule_connectivity_watch(initial=False)

            if not self._closing:
                self.after(0, finish)

        future = bg_worker.submit(_task())
        self._track_background_future("_connectivity_watch", future)

    def _update_maintenance_ui(self):
        enabled = bool(self._maintenance_mode)
        if hasattr(self, "maintenance_button_var"):
            self.maintenance_button_var.set(
                "🛠 Режим обслуживания: ВКЛЮЧЕН"
                if enabled
                else "🛠 Режим обслуживания: выключен"
            )
        self._refresh_problem_button()
        self._refresh_tray_state()

    def toggle_maintenance_mode(self):
        self._maintenance_mode = not bool(self._maintenance_mode)
        self.config_data["maintenance_mode"] = bool(self._maintenance_mode)
        self.persist_config(create_snapshot=False)
        self._update_maintenance_ui()

        if self._maintenance_mode:
            if self.auth._ai_responder_running:
                self.auth.stop_ai_responder(silent=True)
            self.log(
                "🛠 Режим обслуживания включён: новые задачи Автопилота не стартуют, текущие могут спокойно завершиться."
            )
            self._notify_desktop(
                "Режим обслуживания",
                "Новые задачи временно не запускаются.",
            )
        else:
            self.log(
                "▶ Режим обслуживания выключен: очередь снова может запускать готовые задачи."
            )
            self._notify_desktop(
                "Работа продолжена",
                "Режим обслуживания выключен.",
            )
        return self._maintenance_mode

    def _collect_runtime_problems(self):
        problems = []
        now = time.time()

        def add(severity, source, title, details="", account_id=""):
            problems.append({
                "severity": str(severity),
                "source": str(source),
                "title": str(title),
                "details": str(details),
                "account_id": str(account_id or ""),
            })

        if self._maintenance_mode:
            add("info", "Система", "Включён режим обслуживания", "Новые задачи Автопилота временно не запускаются.")

        if not self._network_online:
            add(
                "error",
                "Сеть",
                "Нет соединения с интернетом",
                self._network_last_error or "Ожидание восстановления сети",
            )

        if self._account_sheet_last_error:
            add(
                "warning",
                "Таблицы",
                "Последняя синхронизация таблицы завершилась ошибкой",
                self._account_sheet_last_error,
            )

        try:
            backlog = self._autopilot_backlog_snapshot()
            if backlog.get("ready", 0) and backlog.get("oldest_seconds", 0) >= 600:
                add(
                    "warning",
                    "Автопилот",
                    f"В очереди ждут {backlog['ready']} задач",
                    f"Самая старая задержка: {self._format_backlog_delay(backlog['oldest_seconds'])}",
                )
        except Exception:
            pass

        try:
            watchdog = max(
                60,
                int(float(self.config_data.get("autopilot_task_watchdog_seconds", 900) or 900)),
            )
        except (TypeError, ValueError):
            watchdog = 900

        with self._state_lock:
            worker_meta = {
                key: dict(value)
                for key, value in self._autopilot_running_worker_meta.items()
            }
        for task_id, meta in worker_meta.items():
            started_at = float(meta.get("started_at", now) or now)
            age = max(0.0, now - started_at)
            if age >= watchdog * 0.75:
                add(
                    "warning" if age < watchdog else "error",
                    "Watchdog",
                    f"Долго выполняется задача {meta.get('kind') or task_id}",
                    f"Работает {int(age)} сек из лимита {watchdog} сек",
                )

        for proxy in self.config_data.get("proxies", []):
            status_raw = str(proxy.get("status", "") or "").strip()
            status = status_raw.casefold()
            last_error = str(proxy.get("last_error", "") or "").strip()
            bad = bool(
                last_error
                or proxy.get("geo_mismatch", False)
                or proxy.get("assignment_eligible") is False
                or any(
                    word in status
                    for word in (
                        "ошиб", "недоступ", "не работает", "geo не совп",
                        "failed", "error", "dead", "offline", "unavailable",
                    )
                )
            )
            healthy = any(
                word in status
                for word in (
                    "доступен", "подключ", "работ", "ok", "active", "online",
                )
            )
            unchecked = status in {"", "не проверен", "изменён", "ротирован"}
            if bad or (unchecked and not healthy):
                details = last_error or status_raw or "Требует проверки"
                add(
                    "warning",
                    "Прокси",
                    str(proxy.get("name") or proxy.get("host") or "Proxy"),
                    details,
                )

        for account in self.config_data.get("accounts", []):
            tags = self._account_status_filter_tags(account)
            if "Требуют внимания" in tags or "С ошибкой" in tags:
                add(
                    "warning",
                    "Аккаунт",
                    str(account.get("phone") or account.get("session") or account.get("id")),
                    str(account.get("status") or account.get("last_error") or "Требует внимания"),
                    account.get("id"),
                )

        order = {"error": 0, "warning": 1, "info": 2}
        problems.sort(
            key=lambda item: (
                order.get(item["severity"], 9),
                item["source"].casefold(),
                item["title"].casefold(),
            )
        )
        return problems

    def _refresh_problem_button(self):
        try:
            count = len(self._collect_runtime_problems())
        except Exception:
            count = 0
        if hasattr(self, "health_button_var"):
            self.health_button_var.set(
                f"🩺 Здоровье · {count}" if count else "🩺 Здоровье"
            )

    def _problem_center_refresh(self):
        pending = self._problem_center_after_id
        self._problem_center_after_id = None
        if pending is not None:
            try:
                self.after_cancel(pending)
            except tk.TclError:
                pass
        win = self._problem_center_window
        tree = self._problem_center_tree
        if win is None or tree is None:
            return
        try:
            if not win.winfo_exists():
                return
        except tk.TclError:
            return

        problems = self._collect_runtime_problems()
        signature = tuple(
            (
                item["severity"],
                item["source"],
                item["title"],
                item["details"],
                item["account_id"],
            )
            for item in problems
        )
        if signature != self._problem_center_signature:
            self._problem_center_signature = signature
            for iid in tree.get_children():
                tree.delete(iid)
            icons = {"error": "🔴", "warning": "🟡", "info": "🔵"}
            for index, item in enumerate(problems):
                tree.insert(
                    "",
                    "end",
                    iid=f"problem-{index}",
                    values=(
                        icons.get(item["severity"], "⚪"),
                        item["source"],
                        item["title"],
                        item["details"],
                    ),
                    tags=(item["account_id"],),
                )

        self._refresh_problem_button()
        try:
            seconds = max(
                2,
                min(
                    60,
                    int(float(self.config_data.get("problem_center_refresh_seconds", 5) or 5)),
                ),
            )
        except (TypeError, ValueError):
            seconds = 5
        self._problem_center_after_id = self.after(
            seconds * 1000, self._problem_center_refresh
        )

    def open_problem_center(self):
        """Problems are now a tab inside Health."""
        return self.open_health_analytics(initial_tab="problems")

    def toggle_safe_automation(self):
        if self._cleanup_pause_active or self._export_pause_active:
            return messagebox.showinfo(
                "Автопилот на паузе",
                "Дождитесь завершения обслуживания или экспорта."
            )
        if self._safe_mode_running:
            return self.stop_safe_automation(silent=True)
        return self.start_safe_automation()

    def start_safe_automation(
        self, silent=False, skip_initial_health_check=False, persist_desired=True
    ):
        if self._cleanup_pause_active or self._export_pause_active:
            if not silent:
                messagebox.showinfo("Автопилот на паузе", "Сначала завершите обслуживание или экспорт.")
            return False
        blocking_task = self._blocking_maintenance_task()
        if blocking_task and blocking_task != "проверка базы":
            if not silent:
                messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")
            return False
        if self._safe_mode_running:
            if not silent:
                messagebox.showinfo("Информация", "Автопилот уже запущен.")
            return False
        if not self.config_data.get("accounts", []):
            if not silent:
                messagebox.showwarning("Внимание", "Сначала добавьте хотя бы один аккаунт.")
            return False

        if persist_desired:
            self._set_autopilot_desired_running(True)
        self._safe_mode_running = True
        self._safe_mode_stop_requested = False
        if not silent:
            self.after(0, self.open_autopilot_dashboard)
        self._safe_mode_started_ai = False
        self._test_previewed_sessions.clear()
        mode_name = "ТЕСТ" if self.config_data.get("test_mode", False) else "РАБОТА"
        self._update_autorun_ui()
        self.audit_event("safe_mode_started", details={"test_mode": bool(self.config_data.get("test_mode", False))})
        if self.config_data.get("safe_mode_diagnostics_on_start", True):
            self.run_diagnostics(silent=True)
        async def _task():
            try:
                self.log(f"▶ Автопилот запущен ({mode_name}).")
                if self.config_data.get("safe_mode_health_on_start", True) and not skip_initial_health_check:
                    while getattr(self, "_health_check_running", False) and not self._safe_mode_stop_requested:
                        await asyncio.sleep(0.2)
                    if not self._safe_mode_stop_requested:
                        self._health_check_running = True
                        try:
                            await self._perform_bulk_health_check(automatic=True)
                        finally:
                            self._health_check_running = False
                        self._check_auto_stop_thresholds()
                if self._safe_mode_stop_requested:
                    return

                self._sync_autopilot_schedule()
                self.log(
                    f"🗓 Планировщик активен: рабочее окно {self._autopilot_window_text()}, "
                    f"назначенных задач {len(self.autopilot_scheduler.active_tasks())}."
                )

                while self._safe_mode_running and not self._safe_mode_stop_requested:
                    self._cycle_error_counts = {"banned": 0, "spam": 0, "floodwait": 0, "proxy": 0}
                    self._sync_autopilot_schedule()
                    # Bring the responder to the desired ready-account set before
                    # executing due AI-pair starts, so a scheduled dialog does not
                    # lose its slot merely because clients are still being attached.
                    await self._maintain_autopilot_ai()
                    await self._run_scheduler_due_tasks()
                    self._check_auto_stop_thresholds()
                    if self._safe_mode_stop_requested:
                        break
                    try:
                        tick_seconds = max(0.0, float(self.config_data.get("autopilot_scheduler_tick_seconds", 5)))
                    except (TypeError, ValueError):
                        tick_seconds = 5.0
                    tick_seconds = max(0.05, tick_seconds)
                    deadline = time.monotonic() + tick_seconds
                    # The normal schedule sync still follows the configured tick, but
                    # free worker slots are refilled immediately when any current task ends.
                    while self._safe_mode_running and not self._safe_mode_stop_requested:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        worker_finished = await self._wait_for_autopilot_worker_or_timeout(remaining)
                        if self._safe_mode_stop_requested:
                            break
                        if not worker_finished:
                            break
                        await self._run_scheduler_due_tasks()
                        self._check_auto_stop_thresholds()
            except Exception as exc:
                self._set_autopilot_desired_running(False)
                self.log(f"❌ Автопилот остановлен из-за ошибки: {exc}")
                self._notify_desktop(
                    "Автопилот остановлен",
                    f"Внутренняя ошибка: {type(exc).__name__}. Автовосстановление отключено до ручного запуска.",
                )
                self.audit_event("safe_mode_failed", details={"error_type": type(exc).__name__, "auto_resume_disabled": True})
            finally:
                await self._drain_autopilot_workers()
                if self._safe_mode_started_ai:
                    self.auth.stop_ai_responder(silent=True)
                self._safe_mode_running = False
                self._safe_mode_stop_requested = False
                self._safe_mode_started_ai = False
                if not self._closing:
                    self.after(0, self._update_autorun_ui)
                self.audit_event("safe_mode_stopped")
                if not self._closing:
                    self.log("⏹ Автопилот остановлен.")

        self._safe_mode_future = bg_worker.submit(_task())
        self._track_background_future("_safe_mode_running", self._safe_mode_future)
        return True

    def stop_safe_automation(self, silent=False, persist_desired=True):
        if not self._safe_mode_running:
            if not silent:
                messagebox.showinfo("Информация", "Автопилот уже остановлен.")
            return False
        if persist_desired:
            self._set_autopilot_desired_running(False)
        self._safe_mode_stop_requested = True
        if self._safe_mode_started_ai and self.auth._ai_responder_running:
            self.auth.stop_ai_responder(silent=True)
        self._update_autorun_ui()
        self.log("⏹ Запрошена остановка автопилота...")
        return True

    def run_diagnostics(self, silent=False):
        accounts = list(self.config_data.get("accounts", []))
        profile_records_changed = False
        for account in accounts:
            _profile, changed = self.auth._ensure_client_profile(account)
            profile_records_changed = profile_records_changed or changed
        if profile_records_changed:
            self.persist_config(create_snapshot=True)
        sessions = [str(acc.get("session", "")) for acc in accounts]
        duplicate_sessions = sorted({name for name in sessions if name and sessions.count(name) > 1})
        account_ids = [str(acc.get("id", "")) for acc in accounts]
        duplicate_ids = sorted({value for value in account_ids if value and account_ids.count(value) > 1})
        telegram_user_ids = [
            str(acc.get("telegram_user_id", "")).strip() for acc in accounts
        ]
        duplicate_telegram_user_ids = sorted({
            value for value in telegram_user_ids
            if value and telegram_user_ids.count(value) > 1
        })
        normalized_phones = [
            "".join(char for char in str(acc.get("phone", "")) if char.isdigit())
            for acc in accounts
        ]
        duplicate_phones = sorted({
            value for value in normalized_phones
            if value and normalized_phones.count(value) > 1
        })
        avatar_owners = {}
        for account in accounts:
            for relative_name in account.get("profile_avatar_files", []):
                key = str(relative_name or "").replace("\\", "/").strip().casefold()
                if key:
                    avatar_owners.setdefault(key, []).append(
                        str(account.get("phone") or account.get("session") or account.get("id"))
                    )
        duplicate_profile_avatars = {
            path: owners for path, owners in avatar_owners.items() if len(owners) > 1
        }
        profile_pack_issues = []
        for country in self.countries_for_accounts(accounts):
            if country == "🌐 Другое":
                continue
            for gender in ("male", "female"):
                pack = get_profile_pack(country, gender)
                if not pack.get("ready", False):
                    profile_pack_issues.append({
                        "country": country,
                        "gender": gender,
                        "missing": list(pack.get("missing_fields", [])),
                    })
        missing_sessions = [
            acc.get("phone", "") for acc in accounts
            if not self._session_artifact_paths(acc.get("session", ""))[0].exists()
        ]
        incomplete_runtime = [
            acc.get("phone", "") for acc in accounts
            if not acc.get("fingerprint") or not acc.get("api_profile") or not acc.get("proxy_assignment_done", False)
        ]
        missing_twofa_passwords = [
            acc.get("phone", "") for acc in accounts
            if self.derive_lifecycle_stage(acc) == "twofa_password_required"
        ]
        invalid_proxy_phones = [
            acc.get("phone", "") or acc.get("session", "") for acc in accounts
            if acc.get("proxy") and parse_proxy_universal(acc.get("proxy")) is None
        ]
        invalid_api_phones = []
        client_profile_review = []
        visible_profile_review = []
        for acc in accounts:
            profile = acc.get("client_profile")
            profile_errors, profile_warnings = assess_client_profile(profile)
            account_label = acc.get("phone", "") or acc.get("session", "")
            if profile_errors:
                invalid_api_phones.append(account_label)
            if profile_errors or profile_warnings:
                client_profile_review.append({
                    "account": account_label,
                    "status": acc.get("client_profile_status", ""),
                    "errors": profile_errors,
                    "warnings": profile_warnings,
                })
            if acc.get("profile_plan_version"):
                visible_errors = []
                gender = normalize_profile_gender(acc.get("profile_gender"))
                if gender not in {"male", "female"}:
                    visible_errors.append("пол не закреплён")
                saved_avatar_files = list(acc.get("profile_avatar_files", []))
                existing_avatar_files = self.auth._profile_avatar_paths(acc)
                if len(existing_avatar_files) != len(saved_avatar_files):
                    visible_errors.append("часть файлов закреплённого набора фото отсутствует")
                if visible_errors:
                    visible_profile_review.append({
                        "account": account_label,
                        "errors": visible_errors,
                    })
        direct_connection_phones = [
            acc.get("phone", "") or acc.get("session", "") for acc in accounts if not acc.get("proxy")
        ]
        required_without_proxy = [
            acc.get("phone", "") or acc.get("session", "") for acc in accounts
            if acc.get("proxy_required") and not acc.get("proxy_id")
        ]
        overloaded_proxies = []
        invalid_sticky_proxies = []
        sticky_capacity = []
        sticky_capacity_warnings = []
        for proxy in self.config_data.get("proxies", []):
            proxy_id = str(proxy.get("id", "") or "")
            assigned_accounts = self.proxy_assigned_accounts(proxy_id)
            assigned = len(assigned_accounts)
            limit = self.auth._positive_int(proxy.get("max_accounts", 1), 1, 1)
            if assigned > limit:
                overloaded_proxies.append({
                    "id": proxy_id,
                    "assigned": assigned,
                    "limit": limit,
                })
            if proxy_route_mode(proxy) == "sticky_gateway":
                template = str(proxy.get("sticky_route_template", "") or "")
                sample_route = render_proxy_route(proxy, "diagnostics1234")
                route_error = ""
                if "{session}" not in template:
                    route_error = "в Sticky-шаблоне отсутствует {session}"
                elif not sample_route or parse_proxy_universal(sample_route) is None:
                    route_error = "Sticky-шаблон не образует корректный URL прокси"
                if route_error:
                    invalid_sticky_proxies.append({
                        "id": proxy_id,
                        "enabled": bool(proxy.get("enabled", True)),
                        "error": route_error,
                    })

                max_parallel = self.auth._positive_int(
                    proxy.get("max_parallel", 1), 1, 1
                )
                persistent_ready_accounts = [
                    account for account in assigned_accounts
                    if "Валид" in str(account.get("status", ""))
                    and self.derive_lifecycle_stage(account) == "ready"
                    and self.auth.can_run_outbound(account)[0]
                ]
                capacity_record = {
                    "id": proxy_id,
                    "assigned": assigned,
                    "max_accounts": limit,
                    "persistent_ready_accounts": len(persistent_ready_accounts),
                    "max_parallel_sessions": max_parallel,
                    "active_now": self.auth.proxy_capacity_snapshot(proxy_id)["active"],
                }
                sticky_capacity.append(capacity_record)
                if len(persistent_ready_accounts) > max_parallel:
                    sticky_capacity_warnings.append(capacity_record)
        unverified_proxies = [
            str(proxy.get("id", "")) for proxy in self.config_data.get("proxies", [])
            if proxy.get("enabled", True) and not proxy.get("geo_verified", False)
        ]
        mismatched_proxies = [
            str(proxy.get("id", "")) for proxy in self.config_data.get("proxies", [])
            if proxy.get("geo_mismatch", False)
        ]
        discovery_proxy_id = str(self.config_data.get("proxy_discovery_proxy_id", "") or "")
        discovery_proxy_error = ""
        if discovery_proxy_id:
            try:
                self.auth.discovery_proxy_route(discovery_proxy_id)
            except ValueError as exc:
                discovery_proxy_error = str(exc)
        pending_discovery_sessions = [
            acc.get("session", "") for acc in accounts
            if acc.get("proxy_discovery_pending", False)
        ]
        blocked_proxy_routes = [
            acc.get("phone", "") or acc.get("session", "") for acc in accounts
            if acc.get("proxy_id") and acc.get("proxy_route_status") == "blocked"
        ]
        unverified_account_routes = [
            acc.get("phone", "") or acc.get("session", "") for acc in accounts
            if acc.get("proxy_id")
            and not acc.get("proxy_discovery_pending", False)
            and acc.get("proxy_route_status") != "verified"
        ]
        exit_ip_owners = {}
        for acc in accounts:
            exit_ip = str(acc.get("proxy_exit_ip", "") or "")
            if exit_ip and acc.get("proxy_route_status") == "verified":
                exit_ip_owners.setdefault(exit_ip, []).append(
                    acc.get("phone", "") or acc.get("session", "")
                )
        duplicate_exit_ips = {
            ip: owners for ip, owners in exit_ip_owners.items() if len(owners) > 1
        }
        issues = []

        # System-level checks: disk, persistent JSON state, network and runtime.
        try:
            disk = shutil.disk_usage(BASE_DIR)
            free_disk_gb = disk.free / (1024 ** 3)
        except OSError:
            free_disk_gb = -1.0

        state_json_errors = []
        for state_name in (
            "config.json",
            "autopilot-schedule.json",
            "contact-queue.json",
            "group-join-queue.json",
            "ai-managed-dialogs.json",
            "account-ledger.json",
        ):
            state_path = BASE_DIR / state_name
            if not state_path.is_file():
                continue
            try:
                json.loads(state_path.read_text(encoding="utf-8"))
            except Exception as exc:
                state_json_errors.append(f"{state_name}: {type(exc).__name__}")

        state_snapshots = self.state_snapshot_manager.list_snapshots()
        load_stats = self._load_stats_snapshot()

        if 0 <= free_disk_gb < 1.0:
            issues.append(f"Мало свободного места на диске: {free_disk_gb:.2f} GB")
        if state_json_errors:
            issues.append(f"Повреждены JSON-файлы состояния: {len(state_json_errors)}")
        if not self._network_online:
            issues.append("Нет системного интернет-соединения")
        if self._account_sheet_last_error:
            issues.append("Последняя синхронизация таблицы завершилась ошибкой")
        if bool(self.config_data.get("state_snapshots_enabled", True)) and not state_snapshots:
            issues.append("Ещё нет ни одного маленького снимка состояния")

        if duplicate_sessions:
            issues.append(f"Дубли session: {len(duplicate_sessions)}")
        if duplicate_ids:
            issues.append(f"Дубли ID записей: {len(duplicate_ids)}")
        if missing_sessions:
            issues.append(f"Нет файлов session: {len(missing_sessions)}")
        if incomplete_runtime:
            issues.append(f"Не закреплены API/fingerprint/proxy: {len(incomplete_runtime)}")
        if invalid_proxy_phones:
            issues.append(f"Некорректный закреплённый прокси: {len(invalid_proxy_phones)}")
        if invalid_api_phones:
            issues.append(f"Некорректный API-профиль: {len(invalid_api_phones)}")
        if client_profile_review:
            issues.append(f"Профили устройств требуют проверки: {len(client_profile_review)}")
        if visible_profile_review:
            issues.append(f"Видимые профили требуют проверки: {len(visible_profile_review)}")
        if direct_connection_phones:
            issues.append(f"Явное прямое соединение: {len(direct_connection_phones)}")
        if required_without_proxy:
            issues.append(f"Fail-closed включён без proxy: {len(required_without_proxy)}")
        if overloaded_proxies:
            issues.append(f"Превышен лимит назначений proxy: {len(overloaded_proxies)}")
        enabled_invalid_sticky = [
            item for item in invalid_sticky_proxies if item["enabled"]
        ]
        if enabled_invalid_sticky:
            issues.append(
                f"Некорректные включённые Sticky-шлюзы: {len(enabled_invalid_sticky)}"
            )
        if sticky_capacity_warnings:
            issues.append(
                "Sticky-шлюзов с недостаточным лимитом постоянных Session: "
                f"{len(sticky_capacity_warnings)}"
            )
        if unverified_proxies:
            issues.append(f"Proxy без подтверждённого GEO: {len(unverified_proxies)}")
        if mismatched_proxies:
            issues.append(f"Proxy с несовпадающим GEO: {len(mismatched_proxies)}")
        if discovery_proxy_error:
            issues.append(f"Прокси первичной проверки недоступен: {discovery_proxy_error}")
        if blocked_proxy_routes:
            issues.append(f"Персональные proxy-маршруты заблокированы: {len(blocked_proxy_routes)}")
        if unverified_account_routes:
            issues.append(f"IP аккаунтов ещё не подтверждены: {len(unverified_account_routes)}")
        if duplicate_exit_ips:
            issues.append(f"Повторяющиеся выходные IP аккаунтов: {len(duplicate_exit_ips)}")
        if duplicate_telegram_user_ids:
            issues.append(
                f"Один Telegram-аккаунт импортирован повторно: {len(duplicate_telegram_user_ids)}"
            )
        if duplicate_phones:
            issues.append(f"Повторяющиеся номера аккаунтов: {len(duplicate_phones)}")
        if duplicate_profile_avatars:
            issues.append(
                f"Повторно закреплённые аватарки: {len(duplicate_profile_avatars)}"
            )
        if profile_pack_issues:
            issues.append(f"Неполные профиль-паки GEO/пол: {len(profile_pack_issues)}")
        if self.config_data.get("safe_mode_auto_2fa", True) and missing_twofa_passwords:
            issues.append(f"Нужен текущий пароль 2FA: {len(missing_twofa_passwords)}")
        if (
            self.config_data.get("safe_mode_auto_profile", True)
            and not any(
                path.is_file() and path.suffix.lower() in PROFILE_IMAGE_SUFFIXES
                for path in AVATARS_DIR.rglob("*")
            )
        ):
            issues.append("Папка avatars пуста; аватарка не будет установлена")
        issues.extend(COUNTRY_CATALOG_ERRORS)
        issues.extend(CUSTOM_GEO_ERRORS)

        report = {
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "accounts": len(accounts),
            "test_mode": bool(self.config_data.get("test_mode", False)),
            "safe_mode_running": bool(self._safe_mode_running),
            "ai_running": bool(self.auth._ai_responder_running),
            "duplicate_sessions": duplicate_sessions,
            "duplicate_account_ids": duplicate_ids,
            "duplicate_telegram_user_ids": duplicate_telegram_user_ids,
            "duplicate_phones": duplicate_phones,
            "duplicate_profile_avatars": duplicate_profile_avatars,
            "profile_pack_issues": profile_pack_issues,
            "missing_session_phones": missing_sessions,
            "incomplete_runtime_phones": incomplete_runtime,
            "invalid_proxy_phones": invalid_proxy_phones,
            "invalid_api_phones": invalid_api_phones,
            "client_profiles_requiring_review": client_profile_review,
            "visible_profiles_requiring_review": visible_profile_review,
            "direct_connection_phones": direct_connection_phones,
            "proxy_required_without_assignment": required_without_proxy,
            "overloaded_proxies": overloaded_proxies,
            "invalid_sticky_proxies": invalid_sticky_proxies,
            "sticky_gateway_capacity": sticky_capacity,
            "sticky_gateway_capacity_warnings": sticky_capacity_warnings,
            "unverified_proxy_ids": unverified_proxies,
            "mismatched_proxy_ids": mismatched_proxies,
            "discovery_proxy_id": discovery_proxy_id,
            "discovery_proxy_error": discovery_proxy_error,
            "pending_discovery_sessions": pending_discovery_sessions,
            "blocked_proxy_routes": blocked_proxy_routes,
            "unverified_account_proxy_routes": unverified_account_routes,
            "duplicate_account_exit_ips": duplicate_exit_ips,
            "proxy_exit_stats": {
                str(proxy.get("id", "")): self.auth.proxy_exit_stats(proxy.get("id"))
                for proxy in self.config_data.get("proxies", [])
            },
            "accounts_by_folder": {
                key: sum(1 for account in accounts if account.get("folder") == key)
                for key in ACCOUNT_FOLDERS
            },
            "accounts_by_state": {
                key: sum(1 for account in accounts if account.get("operator_state") == key)
                for key in ACCOUNT_STATES
            },
            "durable_job_counts": self.store.job_counts(),
            "database_schema_version": self.store.get_meta("schema_version", ""),
            "last_backup_at": self.config_data.get("last_backup_at", ""),
            "system": {
                "free_disk_gb": free_disk_gb,
                "network_online": bool(self._network_online),
                "network_last_error": self._network_last_error,
                "state_json_errors": state_json_errors,
                "state_snapshot_count": len(state_snapshots),
                "last_state_snapshot": (
                    state_snapshots[0].name if state_snapshots else ""
                ),
                "maintenance_mode": bool(self._maintenance_mode),
                "load_stats": load_stats,
                "performance_24h": self.runtime_metrics_store.aggregate(hours=24),
                "sheet_last_error": self._account_sheet_last_error,
                "pending_update_packages": [
                    path.name for path in self._pending_update_packages()
                ],
                "graceful_update_running": bool(self._graceful_update_running),
                "background_proxy_health": self.config_data.get("autopilot_proxy_health_last_summary", {}),
                "background_system_check": self.config_data.get("autopilot_system_check_last_summary", {}),
                "deep_diagnostics_running": bool(self._deep_diagnostics_running),
                "notification_unread": self.notification_history.unread_count(),
                "rollback": last_rollback_info(BASE_DIR),
                "locked_session_count": sum(
                    1 for lock in getattr(self.auth, "_session_locks", {}).values()
                    if getattr(lock, "locked", lambda: False)()
                ),
            },
            "proxy_active_operations": {
                str(proxy.get("id", "")): self.auth.proxy_capacity_snapshot(proxy.get("id"))
                for proxy in self.config_data.get("proxies", [])
            },
            "twofa_password_required_phones": missing_twofa_passwords,
            "global_active_operations": int(getattr(self.auth, "_global_active_operations", 0)),
            "tdata_component_available": bool(OPENTELE_AVAILABLE),
            "issues": issues
        }
        report_path = DIAGNOSTICS_DIR / f"diagnostics_{time.strftime('%Y%m%d_%H%M%S')}.json"
        save_json(report_path, report)
        self.audit_event("diagnostics_completed", details={"issues": len(issues)})
        self.log(f"🩺 Диагностика завершена: проблем/предупреждений {len(issues)}.")
        if not silent:
            messagebox.showinfo(
                "Диагностика",
                f"Аккаунтов: {len(accounts)}\nПредупреждений: {len(issues)}\nОтчёт: {report_path.name}"
            )
        return report

    def _start_profile_setup(self, accounts, operation_label="Оформление выбранных профилей"):
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача уже выполняется", f"Сначала завершите: {blocking_task}.")
        if self._cleanup_pause_active or self._export_pause_active:
            return messagebox.showinfo(
                "Фоновая операция", "Сначала завершите обслуживание базы или экспорт."
            )
        if self._safe_mode_running:
            return messagebox.showinfo(
                "Автопилот работает",
                "Для ручного оформления сначала остановите автопилот.",
            )
        valid_accounts = [
            account for account in accounts
            if str(account.get("status", "")).startswith("🟢")
        ]
        if not valid_accounts:
            return messagebox.showwarning(
                "Нет готовых аккаунтов",
                "Сначала проверьте Session. Для оформления нужен статус «Валид».",
            )

        async def _task():
            self.log(f"📦 {operation_label}: {len(valid_accounts)} аккаунтов...")

            async def package_one(acc):
                if self.config_data.get("test_mode", False):
                    plan = self.auth.ensure_profile_plan(acc)
                    self.log(
                        f"🧪 [{acc.get('phone')}] {plan['name']} · "
                        f"@{plan['username']} · "
                        f"{'аватарка выбрана' if plan['avatar_paths'] else 'без аватарки'}"
                    )
                    self.audit_event("manual_profile_preview", acc, {})
                    return
                allowed, reason = self.auth.can_run_outbound(acc)
                if not allowed:
                    self.log(f"⏸ [{acc.get('phone')}] Оформление пропущено: {reason}")
                    return
                try:
                    async with self.auth.account_client(acc) as client:
                        await self.auth._package_account(client, acc)
                except Exception as exc:
                    self.auth.save_error_status(acc, exc)
                    self.log(f"❌ Ошибка оформления {acc.get('phone')}: {exc}")

            await self._run_accounts_parallel(valid_accounts, package_one, operation_label)
            self.after(0, self.refresh_accounts)
            self.log("✅ Оформление выбранных профилей завершено.")

        self._submit_unique_background("_packaging_running", operation_label, _task())

    def _start_profile_maintenance(self, accounts, options):
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача уже выполняется", f"Сначала завершите: {blocking_task}.")
        if self._safe_mode_running:
            return messagebox.showinfo(
                "Автопилот работает",
                "Для ручного изменения профилей сначала остановите автопилот.",
            )
        valid_accounts = [
            account for account in accounts
            if str(account.get("status", "")).startswith("🟢")
        ]
        if not valid_accounts:
            return messagebox.showwarning("Нет готовых аккаунтов", "Сначала проверьте Session.")

        async def _task():
            self.log(f"🧹 Изменение профилей: {len(valid_accounts)} аккаунтов...")

            async def maintain_one(acc):
                if self.config_data.get("test_mode", False):
                    self.log(f"🧪 [{acc.get('phone')}] Изменение профиля не применено.")
                    return
                allowed, reason = self.auth.can_run_outbound(acc)
                if not allowed:
                    self.log(f"⏸ [{acc.get('phone')}] Изменение пропущено: {reason}")
                    return
                try:
                    async with self.auth.account_client(acc) as client:
                        result = await self.auth.apply_profile_maintenance(client, acc, options)
                    self.audit_event("profile_maintenance_completed", acc, result)
                    self.log(f"✓ [{acc.get('phone')}] Профиль обновлён.")
                except Exception as exc:
                    self.auth.save_error_status(acc, exc)
                    self.log(f"❌ [{acc.get('phone')}] Ошибка изменения профиля: {exc}")

            await self._run_accounts_parallel(valid_accounts, maintain_one, "Изменение профилей")
            self.after(0, self.refresh_accounts)
            self.log("✅ Изменение профилей завершено.")

        self._submit_unique_background("_profile_maintenance_running", "изменение профилей", _task())

    def open_profile_manager(self, packs_only=False):
        accounts = [] if packs_only else self.selected_accounts()

        win = self._create_toplevel()
        win.title(
            "Настройки профиль-паков" if packs_only
            else (f"Профили: выбрано {len(accounts)}" if accounts else "Профиль-паки")
        )
        self._size_dialog(win, width_ratio=0.78, height_ratio=0.82, max_width=1380, max_height=940, min_width=1040, min_height=760)
        self._set_adaptive_minsize(win, 900, 620)
        win.transient(self)
        win.grab_set()

        notebook = ttk.Notebook(win)
        notebook.pack(fill="both", expand=True, padx=12, pady=12)
        tab_preview = ttk.Frame(notebook, padding=12)
        tab_actions = ttk.Frame(notebook, padding=12)
        tab_packs = ttk.Frame(notebook, padding=12)
        if accounts:
            notebook.add(tab_preview, text="Предпросмотр")
            notebook.add(tab_actions, text="Очистка и приватность")
        notebook.add(tab_packs, text="Свои профиль-паки")

        ttk.Label(
            tab_preview,
            text=(
                "План закрепляется за аккаунтом: повторное открытие окна не меняет пол, "
                "имя, BIO, username или выбранную аватарку."
            ),
            wraplength=920,
        ).pack(anchor="w", pady=(0, 8))
        preview_frame = ttk.Frame(tab_preview)
        preview_frame.pack(fill="both", expand=True)
        preview_pane = self._create_deferred_panedwindow(
            preview_frame, orient="horizontal"
        )
        preview_pane.pack(fill="both", expand=True)
        preview_table = ttk.Frame(preview_pane)
        preview_card = ttk.LabelFrame(preview_pane, text="Карточка профиля", padding=12)
        preview_pane.add(preview_table, stretch="always", minsize=560)
        preview_pane.add(preview_card, stretch="always", minsize=220)
        preview_table.rowconfigure(0, weight=1)
        preview_table.columnconfigure(0, weight=1)
        preview_tree = ttk.Treeview(
            preview_table,
            columns=("phone", "country", "gender", "name", "username", "bio", "photos"),
            show="headings", height=15,
        )
        for column, title, width in (
            ("phone", "Телефон", 105), ("country", "Страна", 100),
            ("gender", "Пол", 75), ("name", "Имя и фамилия", 140),
            ("username", "Username", 125), ("bio", "BIO", 190),
            ("photos", "Фото", 50),
        ):
            preview_tree.heading(column, text=title)
            preview_tree.column(column, width=width, minwidth=50)
        preview_scroll = ttk.Scrollbar(preview_table, orient="vertical", command=preview_tree.yview)
        preview_x_scroll = ttk.Scrollbar(preview_table, orient="horizontal", command=preview_tree.xview)
        preview_tree.configure(
            yscrollcommand=preview_scroll.set, xscrollcommand=preview_x_scroll.set
        )
        preview_tree.grid(row=0, column=0, sticky="nsew")
        preview_scroll.grid(row=0, column=1, sticky="ns")
        preview_x_scroll.grid(row=1, column=0, sticky="ew")

        avatar_preview_label = ttk.Label(
            preview_card, text="Выберите строку", anchor="center"
        )
        avatar_preview_label.pack(fill="x", ipady=8)
        card_name_var = tk.StringVar(value="—")
        card_username_var = tk.StringVar(value="—")
        card_bio_var = tk.StringVar(value="—")
        card_details_var = tk.StringVar(value="—")
        ttk.Label(
            preview_card, textvariable=card_name_var,
            font=("Segoe UI", 11, "bold"), anchor="center",
        ).pack(fill="x", pady=(8, 2))
        ttk.Label(
            preview_card, textvariable=card_username_var, anchor="center"
        ).pack(fill="x", pady=2)
        ttk.Label(
            preview_card, textvariable=card_bio_var, wraplength=210,
            justify="center", anchor="center",
        ).pack(fill="x", pady=8)
        ttk.Label(
            preview_card, textvariable=card_details_var, wraplength=210,
            justify="center", anchor="center",
        ).pack(fill="x", pady=4)
        preview_plans = {}

        def show_preview_card(_event=None):
            selected = preview_tree.selection()
            if not selected or selected[0] not in preview_plans:
                return
            plan = preview_plans[selected[0]]
            if plan.get("error"):
                card_name_var.set("Профиль-пак не готов")
                card_username_var.set("—")
                card_bio_var.set(plan["error"])
                card_details_var.set(plan.get("country", "🌐 Другое"))
                avatar_preview_label.configure(image="", text="Оформление остановлено")
                avatar_preview_label.image = None
                return
            card_name_var.set(plan["name"] or "—")
            card_username_var.set(f"@{plan['username']}" if plan["username"] else "Без username")
            card_bio_var.set(plan["bio"] or "Без BIO")
            photo_details = (
                "существующее фото"
                if plan.get("avatar_action") == "keep_existing"
                else ("одна аватарка" if plan["avatar_paths"] else "без аватарки")
            )
            card_details_var.set(
                f"{PROFILE_GENDER_LABELS.get(plan['gender'], plan['gender'])} · "
                f"{plan['country']} · {photo_details}"
            )
            avatar_preview_label.configure(
                image="",
                text=(
                    "Существующий аватар\nбудет сохранён"
                    if plan.get("avatar_action") == "keep_existing"
                    else "Фото не найдено"
                ),
            )
            avatar_preview_label.image = None
            if plan["avatar_paths"]:
                try:
                    with Image.open(plan["avatar_paths"][0]) as source_image:
                        image = source_image.convert("RGB")
                        image.thumbnail((210, 210), Image.Resampling.LANCZOS)
                    rendered = ImageTk.PhotoImage(image)
                    avatar_preview_label.configure(image=rendered, text="")
                    avatar_preview_label.image = rendered
                except Exception as exc:
                    avatar_preview_label.configure(text=f"Фото не открыто:\n{exc}")
        preview_tree.bind("<<TreeviewSelect>>", show_preview_card)

        def refresh_preview():
            preview_tree.delete(*preview_tree.get_children())
            preview_plans.clear()
            for index, account in enumerate(accounts):
                item_id = f"profile_{index}"
                try:
                    plan = self.auth.ensure_profile_plan(account)
                except (OSError, ValueError) as exc:
                    plan = {
                        "error": str(exc),
                        "country": str(account.get("country", "") or "🌐 Другое"),
                    }
                    preview_plans[item_id] = plan
                    preview_tree.insert("", "end", iid=item_id, values=(
                        account.get("phone") or account.get("session"),
                        plan["country"], "—", "Пак не готов", "—",
                        str(exc), "—",
                    ))
                    continue
                preview_plans[item_id] = plan
                avatar_label = {
                    "keep_existing": "Сохранить",
                    "reserved": "1",
                    "pool_exhausted": "Нет свободных",
                    "missing_pool": "Нет фото",
                }.get(plan.get("avatar_status"), len(plan["avatar_paths"]))
                preview_tree.insert("", "end", iid=item_id, values=(
                    account.get("phone") or account.get("session"),
                    plan["country"], PROFILE_GENDER_LABELS.get(plan["gender"], plan["gender"]),
                    plan["name"], f"@{plan['username']}" if plan["username"] else "—",
                    str(plan["bio"]).replace("\n", " "),
                    avatar_label,
                ))
            self.persist_config()
            children = preview_tree.get_children()
            if children:
                preview_tree.selection_set(children[0])
                preview_tree.focus(children[0])
                show_preview_card()

        preview_controls = ttk.Frame(tab_preview)
        preview_controls.pack(fill="x", pady=(10, 0))
        gender_choice_var = tk.StringVar(value="Автоматически по проценту")
        ttk.Label(preview_controls, text="При пересоздании:").pack(side="left")
        ttk.Combobox(
            preview_controls, textvariable=gender_choice_var, state="readonly", width=25,
            values=["Автоматически по проценту", "Только мужской", "Только женский"],
        ).pack(side="left", padx=6)

        def regenerate_preview():
            if not messagebox.askyesno(
                "Пересоздать планы?",
                "Сохранённые планы выбранных аккаунтов будут заменены.",
                parent=win,
            ):
                return
            override = {
                "Только мужской": "male", "Только женский": "female",
            }.get(gender_choice_var.get(), "")
            for account in accounts:
                try:
                    self.auth.ensure_profile_plan(
                        account, force=True, gender_override=override
                    )
                except (OSError, ValueError):
                    pass
                account["is_packaged"] = False
                account.pop("profile_retry_after", None)
            refresh_preview()

        ttk.Button(
            preview_controls, text="Пересоздать предпросмотр", command=regenerate_preview
        ).pack(side="left", padx=4)
        ttk.Button(
            preview_controls, text="Оформить выбранные профили", style="Accent.TButton",
            command=lambda: self._start_profile_setup(accounts),
        ).pack(side="right")

        delete_bio_var = tk.BooleanVar(value=False)
        delete_username_var = tk.BooleanVar(value=False)
        delete_avatars_var = tk.BooleanVar(value=False)
        phone_var = tk.StringVar(value="Не менять")
        invites_var = tk.StringVar(value="Не менять")
        calls_var = tk.StringVar(value="Не менять")
        action_frame = ttk.LabelFrame(tab_actions, text="Разовые действия", padding=14)
        action_frame.pack(fill="x")
        ttk.Checkbutton(action_frame, text="Удалить BIO", variable=delete_bio_var).pack(anchor="w", pady=3)
        ttk.Checkbutton(action_frame, text="Удалить username", variable=delete_username_var).pack(anchor="w", pady=3)
        ttk.Checkbutton(action_frame, text="Удалить все фотографии профиля", variable=delete_avatars_var).pack(anchor="w", pady=3)
        privacy_frame = ttk.LabelFrame(tab_actions, text="Приватность", padding=14)
        privacy_frame.pack(fill="x", pady=(12, 0))
        privacy_values = ["Не менять", "Все", "Только контакты", "Никто"]
        for row, (label, variable) in enumerate((
            ("Кто видит номер:", phone_var),
            ("Кто может приглашать в чаты:", invites_var),
            ("Кто может звонить:", calls_var),
        )):
            ttk.Label(privacy_frame, text=label).grid(row=row, column=0, sticky="w", pady=6)
            ttk.Combobox(
                privacy_frame, textvariable=variable, values=privacy_values,
                state="readonly", width=24,
            ).grid(row=row, column=1, sticky="w", padx=10, pady=6)

        privacy_codes = {
            "Не менять": "no_change", "Все": "everyone",
            "Только контакты": "contacts", "Никто": "nobody",
        }

        def apply_maintenance():
            options = {
                "delete_bio": bool(delete_bio_var.get()),
                "delete_username": bool(delete_username_var.get()),
                "delete_avatars": bool(delete_avatars_var.get()),
                "phone_visibility": privacy_codes[phone_var.get()],
                "invite_privacy": privacy_codes[invites_var.get()],
                "call_privacy": privacy_codes[calls_var.get()],
            }
            has_deletion = any(
                options[key] for key in ("delete_bio", "delete_username", "delete_avatars")
            )
            has_privacy_change = any(
                options[key] != "no_change"
                for key in ("phone_visibility", "invite_privacy", "call_privacy")
            )
            if not has_deletion and not has_privacy_change:
                return messagebox.showinfo("Нет изменений", "Выберите хотя бы одно действие.", parent=win)
            if has_deletion and not messagebox.askyesno(
                "Подтвердите удаление",
                f"Удалить выбранные данные у {len(accounts)} аккаунтов?",
                parent=win,
            ):
                return
            self._start_profile_maintenance(accounts, options)

        ttk.Button(
            tab_actions, text="Применить удаление и приватность", style="Accent.TButton",
            command=apply_maintenance,
        ).pack(fill="x", pady=(14, 0))

        ttk.Label(
            tab_packs,
            text=(
                "Структура создаётся автоматически: profile_packs/Страна/пол для текстов и "
                "avatars/Страна/пол для случайных аватарок нужного GEO."
            ),
            wraplength=920,
        ).pack(anchor="w", pady=(0, 10))
        if not accounts:
            ttk.Label(
                tab_packs,
                text=(
                    "Здесь настраиваются только исходные профиль-паки Автопилота. Страны, которые уже есть "
                    "в базе аккаунтов, автоматически появляются в списке; можно загрузить имена, фамилии, BIO, "
                    "шаблоны username и аватарки без ручного запуска оформления."
                ),
                wraplength=920,
                style="Section.TLabel",
            ).pack(anchor="w", pady=(0, 10))
        pack_form = ttk.LabelFrame(tab_packs, text="Загрузить свой пак", padding=14)
        pack_form.pack(fill="x")
        pack_form.columnconfigure(1, weight=1)
        pack_countries = self.countries_for_accounts(
            self.config_data.get("accounts", [])
        )
        if not pack_countries:
            pack_countries = ["🌐 Другое"]
        default_pack_country = (
            str(accounts[0].get("country") or "🌐 Другое")
            if accounts else pack_countries[0]
        )
        pack_country_var = tk.StringVar(value=default_pack_country)
        pack_gender_var = tk.StringVar(value="Женский")
        ttk.Label(pack_form, text="Страна:").grid(row=0, column=0, sticky="w", pady=5)
        ttk.Combobox(
            pack_form, textvariable=pack_country_var, values=pack_countries,
            state="readonly", width=28,
        ).grid(row=0, column=1, sticky="ew", pady=5)
        ttk.Label(pack_form, text="Пол:").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Combobox(
            pack_form, textvariable=pack_gender_var, values=["Мужской", "Женский"],
            state="readonly", width=28,
        ).grid(row=1, column=1, sticky="ew", pady=5)
        pack_status_var = tk.StringVar(value="Файлы ещё не загружались в этом окне.")

        def selected_pack_gender():
            return "male" if pack_gender_var.get() == "Мужской" else "female"

        def import_pack_text(kind, title):
            source = filedialog.askopenfilename(
                parent=win, title=title,
                filetypes=[("Текстовые списки", "*.txt"), ("Все файлы", "*.*")],
            )
            if not source:
                return
            paths = profile_pack_paths(pack_country_var.get(), selected_pack_gender())
            destination = paths[kind]
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            pack_status_var.set(f"Загружено: {destination.relative_to(BASE_DIR)}")

        def import_avatar_set():
            source_name = filedialog.askdirectory(parent=win, title="Папка с аватарками")
            if not source_name:
                return
            source = Path(source_name)
            images = [
                item for item in sorted(source.iterdir())
                if item.is_file() and item.suffix.lower() in PROFILE_IMAGE_SUFFIXES
            ]
            if not images:
                return messagebox.showerror(
                    "Нет фотографий", "В выбранной папке нет JPG, PNG или WEBP.", parent=win
                )
            safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", source.name).strip("_") or "set"
            destination = (
                AVATARS_DIR / country_session_folder(pack_country_var.get()) /
                selected_pack_gender() / f"{safe_name}_{uuid.uuid4().hex[:6]}"
            )
            destination.mkdir(parents=True, exist_ok=False)
            for image_path in images:
                shutil.copy2(image_path, destination / image_path.name)
            pack_status_var.set(
                f"Аватарки: {destination.relative_to(BASE_DIR)} · файлов {len(images)}"
            )

        imports = (
            ("Имена (.txt):", "first_names", "Выберите список имён"),
            ("Фамилии (.txt):", "last_names", "Выберите список фамилий"),
            ("BIO выбранного GEO (.txt):", "bios", "Выберите список BIO"),
            ("Шаблоны username (.txt):", "username_templates", "Выберите шаблоны username"),
        )
        for row, (label, kind, title) in enumerate(imports, start=2):
            ttk.Label(pack_form, text=label).grid(row=row, column=0, sticky="w", pady=5)
            ttk.Button(
                pack_form, text="Выбрать файл",
                command=lambda k=kind, t=title: import_pack_text(k, t),
            ).grid(row=row, column=1, sticky="ew", pady=5)
        ttk.Label(pack_form, text="Папка с аватарками:").grid(row=6, column=0, sticky="w", pady=5)
        ttk.Button(pack_form, text="Выбрать папку", command=import_avatar_set).grid(
            row=6, column=1, sticky="ew", pady=5
        )
        ttk.Label(tab_packs, textvariable=pack_status_var, wraplength=920).pack(anchor="w", pady=(10, 0))
        ttk.Label(
            tab_packs,
            text=(
                "Одна строка = один вариант. Допустимы шаблоны username: {first}, {last}, "
                "{first_initial}, {last_initial}, {rand2}…{rand6}. После загрузки нажмите "
                "«Пересоздать предпросмотр», если хотите применить пак к уже созданным планам."
            ),
            wraplength=920,
        ).pack(anchor="w", pady=(8, 0))

        if accounts:
            refresh_preview()

    def run_mass_packaging(self):
        if self._cleanup_pause_active or self._export_pause_active:
            return messagebox.showinfo(
                "Фоновая операция",
                "Сначала завершите обслуживание базы или экспорт."
            )
        if self._safe_mode_running:
            return messagebox.showinfo(
                "Автопилот работает",
                "Автоматическое оформление уже входит в автопилот. Для ручного запуска сначала выключите его."
            )
        valid_accs = [
            a for a in self.config_data.get("accounts", [])
            if "Валид" in a.get("status", "") and not a.get("is_packaged")
        ]
        if not valid_accs: return messagebox.showinfo("Готово", "Все аккаунты уже упакованы!")
        
        async def _task():
            self.log(f"📦 Запуск массовой упаковки для {len(valid_accs)} аккаунтов...")

            async def package_one(acc):
                if self.config_data.get("test_mode", False):
                    self.log(f"🧪 [{acc.get('phone')}] Тест: ручное оформление не выполнено.")
                    self.audit_event("manual_profile_preview", acc, {})
                    return
                allowed, reason = self.auth.can_run_outbound(acc)
                if not allowed:
                    self.log(f"⏸ [{acc.get('phone')}] Упаковка пропущена: {reason}")
                    return
                try:
                    async with self.auth.account_client(acc) as client:
                        await self.auth._package_account(client, acc)
                except Exception as e:
                    self.auth.save_error_status(acc, e)
                    self.log(f"❌ Ошибка упаковки {acc['phone']}: {e}")

            await self._run_accounts_parallel(valid_accs, package_one, "Оформление профилей")
            self.after(0, self.refresh_accounts)
            self.log("✅ Массовая упаковка завершена!")
        self._submit_unique_background("_packaging_running", "массовая упаковка", _task())

    def _write_session_json_for_account(self, account):
        session_name = str(account.get("session", "")).strip()
        session_files = self._session_artifact_paths(session_name)
        if not session_name or not session_files[0].is_file():
            raise FileNotFoundError(f"Не найден файл Session: {session_name or 'без имени'}")
        client_profile = (
            account.get("client_profile")
            if isinstance(account.get("client_profile"), dict) else {}
        )
        if not client_profile:
            client_profile, _changed = self.auth._ensure_client_profile(account)
        api_profile = api_from_client_profile(client_profile)
        fingerprint = fingerprint_from_client_profile(client_profile)
        proxy = self.auth.proxy_by_id(account.get("proxy_id")) or {}
        visible_profile_plan = self.auth.ensure_profile_plan(account)
        document = {
            "format": "telegram-account-manager-session-metadata",
            "version": 5,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "session_file": f"{Path(session_name).name}.session",
            "phone": account.get("phone", ""),
            "telegram_user_id": account.get("telegram_user_id", ""),
            "country": account.get("country", ""),
            "folder": account.get("folder", "active"),
            "operator_state": account.get("operator_state", "active"),
            "telegram_profile": {
                "plan_version": account.get("profile_plan_version", 3),
                "gender": visible_profile_plan.get("gender", ""),
                "gender_source": visible_profile_plan.get("gender_source", ""),
                "target_name": visible_profile_plan.get("name", ""),
                "target_bio": visible_profile_plan.get("bio", ""),
                "target_username": visible_profile_plan.get("username", ""),
                "avatar_files": list(account.get("profile_avatar_files", [])),
                "has_avatar": account.get("profile_has_avatar"),
                "has_username": account.get("profile_has_username"),
                "privacy_phone": account.get("profile_privacy_phone", "no_change"),
            },
            "client_profile": client_profile,
            "api": {
                "api_id": api_profile.get("api_id", ""),
                "api_hash": api_profile.get("api_hash", ""),
                "platform": api_profile.get("platform", ""),
                "name": api_profile.get("name", ""),
            },
            "device": {
                "device_model": fingerprint.get("device_model", ""),
                "system_version": fingerprint.get("system_version", ""),
                "app_version": fingerprint.get("app_version", ""),
                "lang_code": fingerprint.get("lang_code", ""),
                "system_lang_code": fingerprint.get("system_lang_code", ""),
                "lang_pack": fingerprint.get("lang_pack", ""),
                "device_class": fingerprint.get("device_class", ""),
                "timezone_name": fingerprint.get("timezone_name", ""),
                "timezone_offset_seconds": fingerprint.get("timezone_offset_seconds", ""),
            },
            "proxy": {
                "id": proxy.get("id", ""),
                "route_mode": proxy_route_mode(proxy) if proxy else "",
                "route_session": account.get("proxy_route_session", ""),
                "route_status": account.get("proxy_route_status", ""),
                "type": proxy.get("type", ""),
                "host": proxy.get("host", ""),
                "port": proxy.get("port", ""),
                "user": proxy.get("user", ""),
                "credential_source": "manager",
                "country": proxy.get("country", ""),
                "observed_ip": account.get("proxy_exit_ip", "") or proxy.get("last_ip", ""),
                "observed_country_code": (
                    account.get("proxy_exit_country_code", "")
                    or proxy.get("observed_country_code", "")
                ),
                "geo_verified": bool(proxy.get("geo_verified", False)),
            },
        }
        save_json(session_files[-1], document)
        self.audit_event("session_json_generated", account, {"session": session_name})
        return session_files[-1]

    def generate_selected_session_json(self):
        accounts = self.selected_accounts()
        if not accounts:
            return messagebox.showwarning("📄 Session JSON", "Выберите один или несколько аккаунтов.")
        created = 0
        missing = 0
        for account in accounts:
            try:
                self._write_session_json_for_account(account)
                created += 1
            except (ValueError, FileNotFoundError):
                missing += 1
        messagebox.showinfo(
            "📄 Session JSON",
            f"Создано или обновлено: {created}\nНет файла Session: {missing}\n"
            "Пароли прокси в JSON не дублируются и остаются в менеджере.",
        )

    @staticmethod
    def _path_size(path):
        total = 0
        try:
            for item in Path(path).rglob("*"):
                try:
                    if item.is_file() or item.is_symlink():
                        total += item.lstat().st_size
                except OSError:
                    continue
        except OSError:
            pass
        return total

    @staticmethod
    def _format_storage_size(size):
        value = float(max(0, int(size or 0)))
        for suffix in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
            if value < 1024 or suffix == "ТБ":
                return f"{value:.0f} {suffix}" if suffix == "Б" else f"{value:.1f} {suffix}"
            value /= 1024
        return f"{value:.1f} ТБ"

    @staticmethod
    def _safe_config_integer(value, default, minimum=0):
        try:
            return max(int(minimum), int(value))
        except (TypeError, ValueError):
            return max(int(minimum), int(default))

    @classmethod
    def _purge_expired_quarantine_sync(cls, quarantine_dir, retention_days, now=None):
        """Remove only committed, recognized Trash batches older than the policy."""
        result = {
            "deleted": 0, "bytes": 0, "failed": 0,
            "skipped_unrecognized": 0, "kept": 0,
        }
        try:
            days = max(0, int(retention_days or 0))
        except (TypeError, ValueError):
            days = 0
        root = Path(quarantine_dir)
        try:
            resolved_root = root.resolve(strict=False)
            resolved_sessions = Path(SESSIONS_DIR).resolve(strict=False)
            unsafe = (
                resolved_root == resolved_sessions
                or resolved_sessions in resolved_root.parents
                or resolved_root in resolved_sessions.parents
            )
        except Exception:
            unsafe = True
        if unsafe:
            result["failed"] += 1
            result["blocked_by_session_guard"] = 1
            return result
        if not days or not root.is_dir():
            return result
        cutoff = float(time.time() if now is None else now) - days * 86400
        for batch_dir in sorted(root.glob("cleanup_*")):
            if (
                not batch_dir.is_dir()
                or batch_dir.is_symlink()
                or not re.fullmatch(r"cleanup_\d{8}_\d{6}_[0-9a-fA-F]{6}", batch_dir.name)
            ):
                result["skipped_unrecognized"] += 1
                continue
            manifest_path = batch_dir / "manifest.json"
            if not manifest_path.is_file() or manifest_path.is_symlink():
                result["skipped_unrecognized"] += 1
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                version = int(manifest.get("version", 0))
                records = manifest.get("records")
                created_at = datetime.strptime(
                    str(manifest.get("created_at", "")), "%Y-%m-%d %H:%M:%S"
                ).timestamp()
                recognized_records = bool(records) and all(
                    isinstance(record, dict)
                    and str(record.get("directory", "")) == Path(
                        str(record.get("directory", ""))
                    ).name
                    and isinstance(record.get("files"), list)
                    and all(str(name) == Path(str(name)).name for name in record.get("files", []))
                    for record in records
                )
                if (
                    version not in (2, 3)
                    or str(manifest.get("state", "")) != "committed"
                    or not recognized_records
                ):
                    raise ValueError("unrecognized Trash manifest")
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                result["skipped_unrecognized"] += 1
                continue
            if created_at > cutoff:
                result["kept"] += 1
                continue
            size = cls._path_size(batch_dir)
            try:
                shutil.rmtree(batch_dir)
                result["deleted"] += 1
                result["bytes"] += size
            except OSError:
                result["failed"] += 1
        return result

    async def _apply_storage_retention_async(self):
        backup_days = self._safe_config_integer(
            self.config_data.get("backup_retention_days", 7), 7
        )
        quarantine_days = self._safe_config_integer(
            self.config_data.get("quarantine_retention_days", 7), 7
        )
        backup_count = self._safe_config_integer(
            self.config_data.get("backup_retention_count", 10), 10, minimum=1
        )
        try:
            backup_result = await asyncio.to_thread(
                self.backup_manager.apply_retention,
                backup_count,
                backup_days,
            )
        except Exception as exc:
            backup_result = {"deleted": 0, "bytes": 0, "failed": 1, "error": str(exc)}
        try:
            quarantine_result = await asyncio.to_thread(
                self._purge_expired_quarantine_sync,
                QUARANTINE_DIR,
                quarantine_days,
            )
        except Exception as exc:
            quarantine_result = {"deleted": 0, "bytes": 0, "failed": 1, "error": str(exc)}

        deleted = int(backup_result.get("deleted", 0)) + int(quarantine_result.get("deleted", 0))
        deleted_bytes = int(backup_result.get("bytes", 0)) + int(quarantine_result.get("bytes", 0))
        failed = int(backup_result.get("failed", 0)) + int(quarantine_result.get("failed", 0))
        if deleted or failed:
            details = {
                "backup_retention_days": backup_days,
                "quarantine_retention_days": quarantine_days,
                "backups": backup_result,
                "quarantine_batches": quarantine_result,
            }
            self.audit_event("storage_retention_cleanup", details=details)
        if deleted:
            self.log(
                "🧹 Автоочистка хранилища: удалено backup — "
                f"{backup_result.get('deleted', 0)}, групп Корзины — "
                f"{quarantine_result.get('deleted', 0)}; освобождено "
                f"{self._format_storage_size(deleted_bytes)}."
            )
        if failed:
            self.log(
                "⚠️ Автоочистка пропустила файлы из-за ошибок доступа. "
                "Они будут проверены снова при следующем цикле."
            )
        return {"backups": backup_result, "quarantine": quarantine_result}

    @staticmethod
    def _session_safety_inventory():
        """Return live .session filenames only; never opens or modifies them."""
        root = Path(SESSIONS_DIR)
        result = set()
        try:
            if not root.is_dir():
                return result
            for path in root.rglob("*.session"):
                try:
                    if path.is_file() and not path.is_symlink():
                        result.add(str(path.resolve(strict=False)))
                except OSError:
                    continue
        except OSError:
            pass
        return result

    def _session_safety_guard_can_compare(self):
        """Avoid false alarms while an explicit user-requested session cleanup is running."""
        return not any(
            bool(getattr(self, name, False))
            for name in (
                "_delete_account_running",
                "_cleanup_sessions_running",
                "_cleanup_pause_active",
            )
        )

    def _housekeeping_interval_milliseconds(self):
        try:
            minutes = float(self.config_data.get("runtime_housekeeping_interval_minutes", 60) or 60)
        except (TypeError, ValueError):
            minutes = 60.0
        return max(60_000, int(max(1.0, minutes) * 60 * 1000))

    def _reschedule_housekeeping(self, initial=False):
        if self._housekeeping_after_id is not None:
            try:
                self.after_cancel(self._housekeeping_after_id)
            except Exception:
                pass
            self._housekeeping_after_id = None
        if self._closing or not self.config_data.get("runtime_housekeeping_enabled", True):
            return
        delay_ms = min(300_000, self._housekeeping_interval_milliseconds()) if initial else self._housekeeping_interval_milliseconds()
        self._housekeeping_after_id = self.after(delay_ms, self._housekeeping_tick)

    def _housekeeping_tick(self):
        if self._closing:
            return
        self._housekeeping_after_id = None
        if not self.config_data.get("runtime_housekeeping_enabled", True):
            return

        async def _task():
            session_guard_compare = self._session_safety_guard_can_compare()
            sessions_before = self._session_safety_inventory() if session_guard_compare else set()
            try:
                with self._state_lock:
                    for key, future in list(self._background_futures.items()):
                        if future is None or future.done():
                            self._background_futures.pop(key, None)
                ttl_hours = float(self.config_data.get("runtime_ai_cache_ttl_hours", 24) or 0)
                max_dialogs = int(self.config_data.get("runtime_ai_cache_max_dialogs", 500) or 0)
                cache_result = self.auth.prune_runtime_caches(max(0.0, ttl_hours) * 3600.0, max(0, max_dialogs))
                active_sessions = {str(acc.get("session", "")) for acc in self.config_data.get("accounts", []) if str(acc.get("session", ""))}
                client_result = await self.auth.prune_runtime_clients(active_sessions)
                max_mb = max(0.1, float(self.config_data.get("runtime_log_max_mb", 10) or 10))
                backups = max(1, int(self.config_data.get("runtime_log_backup_count", 5) or 5))
                await asyncio.to_thread(_rotate_log_file, LOG_FILE, int(max_mb * 1024 * 1024), backups)
                await asyncio.to_thread(_rotate_log_file, LOG_FILE.with_name("startup.log"), int(max_mb * 1024 * 1024), backups)
                await asyncio.to_thread(_rotate_log_file, AUDIT_LOG_FILE, int(max_mb * 1024 * 1024), backups)
                maintenance = await asyncio.to_thread(self.store.runtime_maintenance, int(self.config_data.get("runtime_event_retention_days", 90) or 0), int(self.config_data.get("runtime_job_retention_days", 30) or 0))
                await asyncio.to_thread(
                    self.runtime_metrics_store.prune,
                    keep_days=float(self.config_data.get("runtime_metrics_retention_days", 14) or 14),
                    max_lines=int(self.config_data.get("runtime_metrics_max_records", 20000) or 20000),
                )
                import gc
                await asyncio.to_thread(gc.collect)
                with self._state_lock:
                    future_count = sum(1 for future in self._background_futures.values() if future and not future.done())
                clients = list(getattr(self.auth, "_clients", {}).values())
                connected = sum(1 for client in clients if client is not None and client.is_connected())
                snapshot = {
                    "uptime": time.monotonic() - self._runtime_started_monotonic,
                    "ram_mb": self._process_memory_mb(),
                    "futures": future_count,
                    "clients": len(clients),
                    "connected": connected,
                }
                print("[HEALTH] uptime={} ram={:.0f}MB futures={} clients={}/{} ai_dialogs={} stale_clients_released={} events_pruned={} jobs_pruned={}".format(self._format_uptime(snapshot["uptime"]), snapshot["ram_mb"], snapshot["futures"], snapshot["connected"], snapshot["clients"], cache_result.get("history_dialogs", 0), client_result.get("released_clients", 0), maintenance.get("events", 0), maintenance.get("jobs", 0)))
                try:
                    warning_mb = max(0, int(self.config_data.get("runtime_ram_warning_mb", 1536) or 0))
                except (TypeError, ValueError):
                    warning_mb = 1536
                if warning_mb > 0 and snapshot["ram_mb"] > warning_mb:
                    self.log(f"⚠️ RAM программы {snapshot['ram_mb']:.0f} MB превышает настроенный порог {warning_mb} MB. Автопилот продолжает работу; состояние записано в app.log.")

                # Safety tripwire: housekeeping is not supposed to remove live session files.
                # If a .session disappears during this exact maintenance window, stop future
                # housekeeping cycles and record the incident instead of continuing silently.
                if session_guard_compare and self._session_safety_guard_can_compare():
                    sessions_after = self._session_safety_inventory()
                    missing_sessions = sorted(sessions_before - sessions_after)
                    if missing_sessions:
                        self.config_data["runtime_housekeeping_enabled"] = False
                        try:
                            self.persist_config()
                        except Exception:
                            pass
                        details = {
                            "missing_count": len(missing_sessions),
                            "files": [Path(item).name for item in missing_sessions[:50]],
                            "housekeeping_disabled": True,
                        }
                        try:
                            self.audit_event("session_safety_guard_triggered", details=details)
                        except Exception:
                            pass
                        self.log(
                            "🚨 Session Safety Guard: во время housekeeping исчезли live .session файлы. "
                            f"Housekeeping автоматически отключён; файлов: {len(missing_sessions)}. "
                            "Корзина/ручное удаление в эту проверку не входят."
                        )
            finally:
                if not self._closing:
                    self.after(0, self._reschedule_housekeeping)

        started = self._submit_unique_background("_housekeeping_running", "24/7 housekeeping", _task())
        if not started and not self._closing:
            self._reschedule_housekeeping()

    def _reschedule_storage_retention(self, initial=False, retry=False):
        if self._storage_retention_after_id is not None:
            try:
                self.after_cancel(self._storage_retention_after_id)
            except Exception:
                pass
            self._storage_retention_after_id = None
        if self._closing:
            return
        if initial:
            delay_ms = 120_000
        elif retry:
            delay_ms = 60 * 60 * 1000
        else:
            delay_ms = 24 * 60 * 60 * 1000
        self._storage_retention_after_id = self.after(
            delay_ms, self._storage_retention_tick
        )

    def _storage_retention_tick(self):
        if self._closing:
            return
        self._storage_retention_after_id = None
        busy = bool(self._blocking_maintenance_task())
        if busy:
            self._reschedule_storage_retention(retry=True)
            return

        async def _task():
            try:
                await self._apply_storage_retention_async()
            finally:
                if not self._closing:
                    self.after(0, self._reschedule_storage_retention)

        self._submit_unique_background(
            "_storage_retention_running", "автоочистка хранилища", _task()
        )

    def _backup_interval_milliseconds(self):
        try:
            interval_hours = float(self.config_data.get("backup_interval_hours", 24))
        except (TypeError, ValueError):
            interval_hours = 24.0
        return max(60_000, int(max(0.01, interval_hours) * 60 * 60 * 1000))

    def _reschedule_backup(self, initial=False):
        if self._backup_after_id is not None:
            try:
                self.after_cancel(self._backup_after_id)
            except Exception:
                pass
            self._backup_after_id = None
        if self._account_filter_after_id is not None:
            try:
                self.after_cancel(self._account_filter_after_id)
            except Exception:
                pass
            self._account_filter_after_id = None
        if self._closing or not self.config_data.get("backup_enabled", True):
            return
        delay_ms = 60_000 if initial and not self.config_data.get("last_backup_at") else self._backup_interval_milliseconds()
        self._backup_after_id = self.after(delay_ms, self._scheduled_backup_tick)

    async def _create_backup_async(self, reason, password=None):
        retention = self._safe_config_integer(
            self.config_data.get("backup_retention_count", 10), 10, minimum=1
        )
        if password is None:
            password = os.environ.get("TAM_BACKUP_PASSWORD", "")
        self.persist_config(create_snapshot=True)
        path = await asyncio.to_thread(
            self.backup_manager.create_backup,
            CONFIG_FILE, SESSIONS_DIR,
            reason=reason, retention=retention, password=password or None,
        )
        await self._apply_storage_retention_async()
        self.config_data["last_backup_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.config_data["last_backup_file"] = path.name
        self.config_data["last_backup_encrypted"] = bool(password)
        self.persist_config()
        self.audit_event(
            "backup_created",
            details={"reason": reason, "file": path.name, "encrypted": bool(password)},
        )
        protection = "AES-256" if password else "без шифрования"
        self.log(f"💾 Резервная копия создана ({protection}): {path.name}")
        return path

    def _scheduled_backup_tick(self):
        if self._closing:
            return
        self._backup_after_id = None

        async def _task():
            try:
                await self._create_backup_async("scheduled")
            finally:
                if not self._closing:
                    self.after(0, lambda: self._reschedule_backup(initial=False))

        busy = (
            self._safe_mode_running
            or self.auth._ai_responder_running
            or self._manual_login_running
            or self._delete_account_running
            or bool(self._blocking_maintenance_task())
        )
        if not busy:
            self._submit_unique_background("_backup_running", "резервная копия", _task())
        else:
            _task().close()
            self._reschedule_backup(initial=False)

    def create_manual_backup(self):
        if getattr(self, "_backup_running", False):
            return messagebox.showinfo("Резервная копия", "Копирование уже выполняется.")

        password = ""
        if messagebox.askyesno(
            "Защита резервной копии",
            "Защитить backup паролем AES-256?\n\n"
            "Рекомендуется, потому что архив содержит Session и настройки.",
            parent=self,
        ):
            password = simpledialog.askstring(
                "Пароль backup",
                "Введите пароль (минимум 8 символов). Он нигде не сохраняется:",
                show="*", parent=self,
            )
            if password is None:
                return
            if len(password) < 8:
                return messagebox.showwarning(
                    "Слабый пароль", "Введите не меньше 8 символов.", parent=self
                )

        async def _task():
            path = await self._create_backup_async("manual", password=password)
            if not self._closing:
                self.after(0, lambda: messagebox.showinfo(
                    "Резервная копия", f"Копия создана:\n{path}", parent=self
                ))

        self._submit_unique_background("_backup_running", "резервная копия", _task())

    def restore_backup_dialog(self):
        if self._safe_mode_running or self.auth._ai_responder_running or self._blocking_maintenance_task():
            return messagebox.showinfo(
                "Восстановление",
                "Остановите автопилот, AI и текущие задачи перед восстановлением.",
            )
        backup_path = filedialog.askopenfilename(
            parent=self, title="Выберите резервную копию",
            filetypes=[("Backup ZIP", "*.zip")],
            initialdir=str(BACKUPS_DIR),
        )
        if not backup_path:
            return
        if not messagebox.askyesno(
            "Подтверждение восстановления",
            "Копия будет проверена и применена при следующем запуске программы. Продолжить?",
            parent=self,
        ):
            return
        try:
            password = None
            if self.backup_manager.backup_requires_password(backup_path):
                password = simpledialog.askstring(
                    "Пароль backup", "Введите пароль зашифрованной резервной копии:",
                    show="*", parent=self,
                )
                if password is None:
                    return
            self.backup_manager.stage_restore(
                backup_path, RESTORE_STAGE_DIR, password=password
            )
            self.audit_event(
                "backup_restore_staged",
                details={"file": Path(backup_path).name, "encrypted": bool(password)},
            )
        except Exception as exc:
            return messagebox.showerror("Ошибка восстановления", str(exc), parent=self)
        messagebox.showinfo(
            "Восстановление подготовлено",
            "Закройте и заново запустите программу. На старте будут восстановлены база, настройки и Session.",
            parent=self,
        )

    def _health_interval_milliseconds(self):
        try:
            interval_hours = float(self.config_data.get("health_check_interval_hours", 12))
        except (TypeError, ValueError):
            interval_hours = 12.0
        return max(1_000, int(max(0.000001, interval_hours) * 60 * 60 * 1000))

    def _reschedule_health_check(self, initial=False):
        if self._health_check_after_id is not None:
            try:
                self.after_cancel(self._health_check_after_id)
            except Exception:
                pass
            self._health_check_after_id = None
        if self._closing or not self.config_data.get("health_check_enabled", True):
            return
        if initial and self.config_data.get("health_check_on_start", True):
            try:
                start_delay_seconds = int(self.config_data.get("health_check_start_delay_seconds", 60))
            except (TypeError, ValueError):
                start_delay_seconds = 60
            delay_ms = max(1, start_delay_seconds * 1000)
        else:
            delay_ms = self._health_interval_milliseconds()
        self._health_check_after_id = self.after(delay_ms, self._scheduled_health_tick)

    def _scheduled_health_tick(self):
        if self._closing:
            return
        self._health_check_after_id = None
        if not self.config_data.get("health_check_enabled", True):
            return
        if (
            not self._safe_mode_running
            and not self.auth._ai_responder_running
            and not self._manual_login_running
            and not self._delete_account_running
            and not self._cleanup_pause_active
            and not self._export_pause_active
            and not self._blocking_maintenance_task()
        ):
            self.run_bulk_health_check(automatic=True)
        self._health_check_after_id = self.after(self._health_interval_milliseconds(), self._scheduled_health_tick)

    @staticmethod
    def _proxy_country_is_compatible(proxy_country, account_country):
        proxy_country = str(proxy_country or "")
        account_country = str(account_country or "")
        if proxy_country == account_country:
            return True
        return (
            proxy_country == "🇰🇿/🇷🇺 СНГ"
            and account_country in {"🇰🇿 Казахстан", "🇷🇺 Россия"}
        )

    def _assign_proxy_after_country_discovery(self, acc, previous_country):
        """Replace an import/discovery route with a proxy matching the real phone GEO."""
        country = str(acc.get("country", "") or "🌐 Другое")
        discovery_pending = bool(acc.pop("proxy_discovery_pending", False))
        discovery_proxy_id = str(acc.pop("discovery_proxy_id_used", "") or "")
        country_changed = str(previous_country or "") != country
        if not self.config_data.get("proxy_auto_assign_by_geo", True):
            if not discovery_pending:
                return False
            old_proxy_id = str(acc.get("proxy_id", "") or "")
            self.auth.clear_account_proxy(acc)
            acc["proxy_required"] = bool(
                self.config_data.get("proxy_require_for_new_accounts", False)
            )
            acc["connection_mode"] = "blocked" if acc["proxy_required"] else "direct"
            self.audit_event(
                "discovery_proxy_released",
                acc,
                {"country": country, "old_proxy_id": old_proxy_id},
            )
            return True
        current_proxy = self.auth.proxy_by_id(acc.get("proxy_id"))
        if (
            not discovery_pending
            and not country_changed
            and current_proxy
            and self._proxy_country_is_compatible(current_proxy.get("country"), country)
        ):
            return False
        if (
            current_proxy
            and self._proxy_country_is_compatible(current_proxy.get("country"), country)
            and not discovery_proxy_id
        ):
            acc["proxy_assignment_done"] = True
            acc["proxy_required"] = True
            acc["connection_mode"] = "proxy"
            return discovery_pending or country_changed

        old_proxy_id = str(acc.get("proxy_id", "") or "")
        proxy_str, _, proxy_id = self.auth._get_proxy_by_geo(
            country,
            exclude_ids={discovery_proxy_id} if discovery_proxy_id else None,
            account=acc,
        )
        if not proxy_id and current_proxy and self._proxy_country_is_compatible(
            current_proxy.get("country"), country
        ):
            proxy_str, proxy_id = self.auth.bind_account_proxy(
                acc, current_proxy.get("id"), required=True
            )
        acc["proxy"] = proxy_str or ""
        acc["proxy_id"] = proxy_id or ""
        acc["proxy_assignment_done"] = True
        acc["proxy_required"] = bool(proxy_str) or bool(
            self.config_data.get("proxy_require_for_new_accounts", False)
        )
        if proxy_str:
            acc["connection_mode"] = "proxy"
        elif acc["proxy_required"]:
            acc["connection_mode"] = "blocked"
        else:
            acc["connection_mode"] = "direct"
        self.audit_event(
            "proxy_reassigned_after_country_discovery",
            acc,
            {
                "country": country,
                "old_proxy_id": old_proxy_id,
                "new_proxy_id": str(proxy_id or ""),
            },
        )
        if proxy_id:
            self.log(f"🌍 [{acc.get('phone')}] назначен прокси для {country}.")
        else:
            self.log(f"⚠️ [{acc.get('phone')}] для {country} нет подходящего проверенного прокси.")
        return True

    @staticmethod
    def _remove_empty_session_parents(path):
        current = Path(path).parent
        root = SESSIONS_DIR.resolve()
        while current != root:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def _organize_verified_session(self, acc):
        """Rename and move a closed Session after Telegram returned the real phone."""
        phone = str(acc.get("phone", "") or "")
        country = str(acc.get("country", "") or "🌐 Другое")
        old_reference = normalize_session_reference(acc.get("session", ""))
        target_reference = canonical_session_reference(phone, country)
        old_paths = self._session_artifact_paths(old_reference)
        if old_reference == target_reference:
            acc["session_storage_folder"] = country_session_folder(country)
            acc["session_organized"] = True
            return False
        if not old_paths[0].is_file():
            raise FileNotFoundError(f"Не найден файл {old_paths[0].name}")

        target_paths = self._session_artifact_paths(target_reference)
        if any(path.exists() for path in target_paths):
            identity_suffix = str(acc.get("telegram_user_id") or acc.get("id") or uuid.uuid4().hex)
            target_reference = canonical_session_reference(phone, country, identity_suffix[-12:])
            target_paths = self._session_artifact_paths(target_reference)
        counter = 2
        while any(path.exists() for path in target_paths):
            target_reference = canonical_session_reference(phone, country, str(counter))
            target_paths = self._session_artifact_paths(target_reference)
            counter += 1

        target_paths[0].parent.mkdir(parents=True, exist_ok=True)
        moved = []
        try:
            for source, destination in zip(old_paths, target_paths):
                if not source.is_file():
                    continue
                os.replace(source, destination)
                moved.append((source, destination))
        except Exception:
            for source, destination in reversed(moved):
                if destination.exists() and not source.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(destination, source)
            raise

        metadata_path = target_paths[-1]
        if metadata_path.is_file():
            try:
                with open(metadata_path, "r", encoding="utf-8") as metadata_file:
                    metadata = json.load(metadata_file)
                if isinstance(metadata, dict) and metadata.get("format") == "telegram-account-manager-session-metadata":
                    metadata["session_file"] = f"{target_reference}.session"
                    metadata["phone"] = phone
                    metadata["country"] = country
                    save_json(metadata_path, metadata)
            except Exception as exc:
                self.log(f"⚠️ [{phone}] JSON Session не обновлён после переноса: {exc}")

        acc["session"] = target_reference
        acc["session_storage_folder"] = country_session_folder(country)
        acc["session_organized"] = True
        self.auth._session_locks.pop(old_reference, None)
        self._remove_empty_session_parents(old_paths[0])
        self.audit_event(
            "session_organized_by_country",
            acc,
            {"from": old_reference, "to": target_reference, "country": country},
        )
        self.log(f"📁 [{phone}] Session перенесена: {target_reference}.session")
        return True

    def _spam_check_due(self, acc, *, force=False):
        if force:
            return True
        if not self.config_data.get("spam_check_enabled", True):
            return False
        try:
            interval = max(
                0.1, float(self.config_data.get("spam_check_interval_hours", 24) or 24)
            )
        except (TypeError, ValueError):
            interval = 24.0
        last_epoch = float(acc.get("spam_bot_checked_epoch", 0) or 0)
        return not last_epoch or time.time() - last_epoch >= interval * 3600

    def _capture_telegram_restrictions(self, acc, me):
        reasons = self.auth.telegram_restriction_reasons(me)
        was_restricted = bool(acc.get("telegram_restricted"))
        acc["telegram_restriction_reasons"] = reasons
        acc["telegram_restricted"] = bool(getattr(me, "restricted", False) or reasons)
        if acc["telegram_restricted"]:
            acc["telegram_restriction_clear_streak"] = 0
            acc["restriction_state"] = "telegram_restricted"
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "TelegramRestricted"
            acc["manual_review_required"] = True
            acc["status"] = "🟡 Telegram сообщает ограничение"
            self.audit_event(
                "telegram_restriction_observed", acc,
                {"reasons": reasons[:3]},
            )
            return

        if was_restricted or acc.get("outbound_pause_reason") == "TelegramRestricted":
            clear_streak = int(acc.get("telegram_restriction_clear_streak", 0) or 0) + 1
            acc["telegram_restriction_clear_streak"] = clear_streak
            if clear_streak >= 2:
                acc["restriction_state"] = "none"
                acc["outbound_paused"] = False
                acc.pop("outbound_pause_reason", None)
                acc["manual_review_required"] = False
                self.audit_event("telegram_restriction_cleared", acc, {})

    @staticmethod
    def _account_identity_order(account):
        return (
            str(account.get("added_at") or account.get("created_at") or "9999"),
            str(account.get("id", "")),
        )

    def _reconcile_telegram_identity_duplicates(self, telegram_user_id):
        """Keep one canonical record and fail-close repeated Sessions of one account."""
        identity = str(telegram_user_id or "").strip()
        if not identity:
            return None, []
        with self._state_lock:
            matches = [
                account for account in self.config_data.get("accounts", [])
                if str(account.get("telegram_user_id", "")).strip() == identity
            ]
            if len(matches) < 2:
                survivor = matches[0] if matches else None
                if (
                    survivor is not None
                    and survivor.get("outbound_pause_reason") == "DuplicateTelegramAccount"
                ):
                    survivor.pop("duplicate_of_account_id", None)
                    survivor.pop("duplicate_telegram_user_id", None)
                    survivor.pop("duplicate_session_account_ids", None)
                    survivor.pop("outbound_pause_reason", None)
                    survivor["outbound_paused"] = False
                    survivor["manual_review_required"] = False
                    survivor["restriction_state"] = "none"
                    survivor["status"] = "⚪ Повторная проверка"
                    self.audit_event(
                        "duplicate_telegram_account_released", survivor, {}
                    )
                return survivor, []
            canonical = min(matches, key=self._account_identity_order)
            duplicates = [account for account in matches if account is not canonical]
            duplicate_ids = [str(account.get("id", "")) for account in duplicates]
            canonical["duplicate_session_account_ids"] = duplicate_ids
            for duplicate in duplicates:
                already_marked = (
                    str(duplicate.get("duplicate_of_account_id", ""))
                    == str(canonical.get("id", ""))
                )
                duplicate["duplicate_of_account_id"] = str(canonical.get("id", ""))
                duplicate["duplicate_telegram_user_id"] = identity
                duplicate["outbound_paused"] = True
                duplicate["outbound_pause_reason"] = "DuplicateTelegramAccount"
                duplicate["manual_review_required"] = True
                duplicate["restriction_state"] = "technical"
                duplicate["status"] = "🟠 Дубликат Telegram-аккаунта"
                if not already_marked:
                    self.audit_event(
                        "duplicate_telegram_account_blocked",
                        duplicate,
                        {"canonical_account_id": str(canonical.get("id", ""))},
                    )
            return canonical, duplicates

    def _apply_authorized_fail_closed_state(self, acc):
        """Mark authorization healthy without clearing an unrelated safety block."""
        reason = str(acc.get("outbound_pause_reason", "") or "")
        if acc.get("telegram_restricted") or reason == "TelegramRestricted":
            acc["status"] = "🟡 Telegram сообщает ограничение"
            return
        if (
            acc.get("proxy_route_status") == "blocked"
            or acc.get("connection_mode") == "blocked"
            or reason == "ProxyRoute"
        ):
            acc["status"] = "🟠 Прокси-маршрут заблокирован"
            acc["restriction_state"] = "technical"
            acc["outbound_paused"] = True
            acc["outbound_pause_reason"] = "ProxyRoute"
            acc["manual_review_required"] = True
            return
        if reason in {"PeerFlood", "SpamBot"}:
            acc["status"] = (
                "🟡 Постоянное ограничение сообщений"
                if acc.get("spam_bot_status") == "permanent"
                else "🟡 Ограничение сообщений"
            )
            return
        if reason == "SpamBotUnknown":
            acc["status"] = "🟡 SpamBot: результат не подтверждён"
            return
        if acc.get("outbound_paused") and reason not in {"", "SessionError"}:
            return

        acc["status"] = "🟢 Валид"
        acc["restriction_state"] = "none"
        acc["last_error_category"] = ""
        acc["outbound_paused"] = False
        acc.pop("outbound_pause_reason", None)
        acc.pop("cooldown_until", None)
        acc["manual_review_required"] = False
        acc.pop("last_error", None)
        acc.pop("last_error_at", None)

    async def _check_spam_for_account(self, client, acc, *, force=False):
        if self.config_data.get("test_mode", False):
            self.log(
                f"🧪 [{acc.get('phone')}] Тест: запрос /start официальному SpamBot не отправлен."
            )
            return None
        if not self._spam_check_due(acc, force=force):
            return None
        result = await self.auth.check_spam_bot(client, acc)
        self.log(f"🛡 [{acc.get('phone')}] {result.get('summary', 'SpamBot проверен')}.")
        return result

    async def _perform_bulk_health_check(self, automatic=False, accounts=None):
        full_scope = accounts is None
        accs = list(self.config_data.get("accounts", []) if full_scope else accounts)
        if not accs:
            return True
        prefix = "Автоматическая" if automatic else "Ручная"
        scope_label = "базы" if full_scope else f"выбранных аккаунтов ({len(accs)})"
        self.log(f"⚡ {prefix} проверка авторизации и состояния {scope_label}...")

        async def check_one(acc):
            if acc.get("outbound_pause_reason") == "FloodWait":
                allowed, reason = self.auth.can_run_outbound(acc)
                if not allowed:
                    self.log(f"⏸ [{acc.get('phone')}] Проверка отложена: {reason}")
                    self.audit_event("health_check_deferred", acc, {"reason": "FloodWait"})
                    return
            verified_account = False
            previous_country = str(acc.get("country", "") or "")
            try:
                async with self.auth.account_client(acc) as client:
                    authorized = await client.is_user_authorized()
                    if authorized:
                        me = await client.get_me()
                        if not me:
                            raise RuntimeError("Telegram не вернул данные текущего пользователя")
                        verified_account = True
                        self._capture_telegram_restrictions(acc, me)
                        acc["telegram_user_id"] = str(me.id)
                        if getattr(me, "phone", None):
                            acc["phone"] = f"+{str(me.phone).lstrip('+')}"
                            acc["country"] = detect_country_by_phone(acc["phone"])
                        self._reconcile_telegram_identity_duplicates(me.id)
                        current_name = " ".join(
                            part for part in (
                                str(getattr(me, "first_name", "") or "").strip(),
                                str(getattr(me, "last_name", "") or "").strip()
                            ) if part
                        ).strip()
                        if current_name and not acc.get("profile_identity_verified", False):
                            acc["name"] = current_name
                            acc["profile_identity_verified"] = True
                        acc["username"] = f"@{me.username}" if getattr(me, "username", None) else ""
                        acc["profile_has_username"] = bool(getattr(me, "username", None))
                        acc["profile_has_avatar"] = bool(getattr(me, "photo", None)) and not isinstance(
                            getattr(me, "photo", None), types.UserProfilePhotoEmpty
                        )
                        try:
                            full_user = await client(functions.users.GetFullUserRequest(me))
                            acc["profile_bio"] = str(
                                getattr(full_user.full_user, "about", "") or ""
                            ).strip()[:70]
                        except ACCOUNT_STATUS_ERRORS:
                            raise
                        except Exception as profile_error:
                            acc["last_profile_read_error"] = str(profile_error)[:500]
                        previous_twofa_status = acc.get("twofa_status", "unknown")
                        await self.auth.refresh_twofa_state(client, acc)
                        if acc.get("proxy_id"):
                            try:
                                await self.auth.observe_proxy_authorization(client, acc)
                            except Exception as proxy_observation_error:
                                acc["last_proxy_observation_error"] = str(proxy_observation_error)[:500]
                                self.log(
                                    f"⚠️ [{acc.get('phone')}] IP прокси не удалось зафиксировать: "
                                    f"{proxy_observation_error}"
                                )
                        if previous_twofa_status != acc.get("twofa_status"):
                            self.audit_event(
                                "twofa_state_changed", acc,
                                {"from": previous_twofa_status, "to": acc.get("twofa_status")}
                            )
                        self._apply_authorized_fail_closed_state(acc)
                        if acc.get("outbound_pause_reason") in {
                            "PeerFlood", "SpamBot", "SpamBotUnknown",
                            "ProxyRoute", "TelegramRestricted", "DuplicateTelegramAccount",
                        }:
                            self.log(
                                f"⏸ [{acc.get('phone')}] Авторизация жива, "
                                "но защитная пауза сохранена до подтверждённой проверки."
                            )
                        if acc.get("outbound_pause_reason") != "DuplicateTelegramAccount":
                            await self._check_spam_for_account(client, acc)
                    else:
                        acc["status"] = "🔴 Требуется вход"
                        acc["restriction_state"] = "authorization_required"
                        acc["last_error_category"] = "session"
                        acc["outbound_paused"] = True
                        acc["outbound_pause_reason"] = "SessionError"
                        acc["manual_review_required"] = True
            except Exception as e:
                self.auth.save_error_status(acc, e)
            if verified_account:
                if (
                    previous_country != str(acc.get("country", "") or "")
                    and not acc.get("is_packaged")
                    and acc.get("profile_gender_source") != "imported_json"
                ):
                    for profile_key in (
                        "profile_gender", "profile_gender_source", "profile_target_name",
                        "profile_target_bio", "profile_target_username",
                        "profile_avatar_files", "profile_avatar_source",
                        "profile_pack_custom", "profile_plan_created_at",
                    ):
                        acc.pop(profile_key, None)
                try:
                    self._assign_proxy_after_country_discovery(acc, previous_country)
                    self._organize_verified_session(acc)
                except Exception as organization_error:
                    acc["session_organization_error"] = str(organization_error)[:500]
                    self.audit_event(
                        "session_organization_failed",
                        acc,
                        {"error_type": type(organization_error).__name__},
                    )
                    self.log(
                        f"⚠️ [{acc.get('phone')}] аккаунт проверен, но Session не перенесена: "
                        f"{organization_error}"
                    )
            acc["last_health_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            update_account_health(acc)
            if verified_account:
                self._advance_safe_adaptation(acc)
            self.update_account_lifecycle(acc)
            self.audit_event(
                "health_check_completed", acc,
                {
                    "status": acc.get("status", ""),
                    "health_score": acc.get("health_score", 0),
                    "health_level": acc.get("health_level", "critical"),
                    "spam_bot_status": acc.get("spam_bot_status", "not_checked"),
                },
            )
            self.save_account_entry(acc, refresh=False)

        all_workers_completed = await self._run_accounts_parallel(
            accs, check_one, "Проверка базы"
        )
        if full_scope:
            self.config_data["last_health_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.persist_config()
        self.after(0, self.refresh_accounts)
        self.after(0, self.refresh_proxy_table)
        if all_workers_completed:
            self.log("✅ Проверка авторизации и состояния завершена.")
        else:
            self.log("⚠️ Проверка завершена с внутренними ошибками; смотрите журнал.")
        return bool(all_workers_completed)

    def run_bulk_health_check(self, automatic=False, on_complete=None):
        if not self.config_data.get("accounts", []):
            if callable(on_complete):
                self.after(0, lambda: on_complete(True))
            return True

        async def _task():
            completed = False
            try:
                completed = await self._perform_bulk_health_check(automatic=automatic)
            finally:
                if callable(on_complete) and not self._closing:
                    self.after(100, lambda success=completed: on_complete(success))

        return self._submit_unique_background("_health_check_running", "проверка базы", _task())

    def _run_spam_restriction_check(self, accounts):
        accounts = list(accounts or [])
        if not accounts:
            return False

        async def worker(acc):
            if acc.get("outbound_pause_reason") == "FloodWait":
                allowed, reason = self.auth.can_run_outbound(acc)
                if not allowed:
                    self.log(f"⏸ [{acc.get('phone')}] SpamBot отложен: {reason}")
                    self.audit_event("spam_check_deferred", acc, {"reason": "FloodWait"})
                    update_account_health(acc)
                    self.save_account_entry(acc, refresh=False)
                    return
            try:
                async with self.auth.account_client(acc) as client:
                    if not await client.is_user_authorized():
                        acc["status"] = "🔴 Требуется вход"
                        acc["restriction_state"] = "authorization_required"
                        acc["outbound_paused"] = True
                        acc["outbound_pause_reason"] = "SessionError"
                        acc["manual_review_required"] = True
                    else:
                        me = await client.get_me()
                        if me:
                            self._capture_telegram_restrictions(acc, me)
                        if acc.get("outbound_pause_reason") == "DuplicateTelegramAccount":
                            self.log(
                                f"⏸ [{acc.get('phone')}] SpamBot пропущен для дубликата Session."
                            )
                        else:
                            await self._check_spam_for_account(client, acc, force=True)
            except Exception as exc:
                self.auth.save_error_status(acc, exc)
            acc["last_health_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            update_account_health(acc)
            self._advance_safe_adaptation(acc)
            self.update_account_lifecycle(acc)
            self.save_account_entry(acc, refresh=False)

        async def task():
            self.log(f"🛡 Проверка SpamBot и ограничений: {len(accounts)} аккаунтов...")
            await self._run_accounts_parallel(accounts, worker, "SpamBot")
            self.persist_config()
            if not self._closing:
                self.after(0, self.refresh_accounts)
                self.after(0, self.update_dashboard)
            self.log("✅ Проверка SpamBot и ограничений завершена.")

        return self._submit_unique_background(
            "_spam_check_running", "проверка SpamBot", task()
        )

    def check_selected_spam_restrictions(self):
        accounts = self.selected_accounts()
        if not accounts:
            if not self.config_data.get("accounts", []):
                return messagebox.showinfo("Проверка ограничений", "В базе пока нет аккаунтов.")
            if not messagebox.askyesno(
                "Проверить всю базу?",
                "Аккаунты в таблице не выбраны. Проверить ограничения у всех аккаунтов?",
            ):
                return False
            accounts = list(self.config_data.get("accounts", []))
        return self._run_spam_restriction_check(accounts)

    def open_health_analytics(self, initial_tab="health"):
        started = time.perf_counter()
        existing = getattr(
            self, "_health_analytics_window", None
        )
        try:
            exists = (
                existing is not None
                and existing.winfo_exists()
            )
        except tk.TclError:
            exists = False

        if exists:
            existing.deiconify()
            existing.lift()
            notebook = getattr(
                self, "_health_notebook", None
            )
            if notebook is not None:
                try:
                    notebook.select(
                        1
                        if initial_tab == "problems"
                        else 0
                    )
                except tk.TclError:
                    pass
            refresh = getattr(
                self, "_health_analytics_refresh", None
            )
            if callable(refresh):
                refresh(0)
            if initial_tab == "problems":
                self._problem_center_refresh()
            self._ui_perf_end(
                "health:cached_open", started
            )
            return existing

        win = self._create_toplevel()
        self._health_analytics_window = win
        self._problem_center_window = win
        win.title("🩺 Здоровье и проблемы")
        self._size_dialog(
            win,
            width_ratio=0.86,
            height_ratio=0.82,
            max_width=1540,
            max_height=940,
            min_width=1120,
            min_height=760,
        )
        self._set_adaptive_minsize(
            win, 980, 580
        )
        win.transient(self)

        shell = ttk.Frame(win, padding=10)
        shell.pack(fill="both", expand=True)
        notebook = ttk.Notebook(shell)
        notebook.pack(fill="both", expand=True)
        self._health_notebook = notebook

        health_root = ttk.Frame(
            notebook, padding=8
        )
        problems_root = ttk.Frame(
            notebook, padding=8
        )
        notebook.add(
            health_root, text="🩺 Здоровье"
        )
        notebook.add(
            problems_root, text="⚠️ Проблемы"
        )
        root = health_root

        summary_frame = ttk.Frame(root)
        summary_frame.pack(
            fill="x", pady=(0, 8)
        )
        summary_vars = {
            key: tk.StringVar(value="0")
            for key in (
                "all",
                "healthy",
                "attention",
                "restricted",
                "critical",
                "unchecked",
            )
        }
        for column, (key, title) in enumerate((
            ("all", "Всего"),
            ("healthy", "Здоровы"),
            ("attention", "Внимание"),
            ("restricted", "Ограничены"),
            ("critical", "Критично"),
            ("unchecked", "SpamBot не проверен"),
        )):
            summary_frame.columnconfigure(
                column, weight=1
            )
            card = ttk.LabelFrame(
                summary_frame,
                text=title,
                padding=8,
            )
            card.grid(
                row=0,
                column=column,
                sticky="nsew",
                padx=3,
            )
            ttk.Label(
                card,
                textvariable=summary_vars[key],
                font=("Segoe UI", 16, "bold"),
            ).pack()

        trend_var = tk.StringVar(
            value="События загружаются..."
        )
        ttk.Label(
            root,
            textvariable=trend_var,
            style="Section.TLabel",
        ).pack(anchor="w", pady=(2, 8))

        filters = ttk.Frame(root)
        filters.pack(fill="x", pady=(0, 6))
        level_var = tk.StringVar(
            value="Все состояния"
        )
        country_var = tk.StringVar(
            value="Все страны"
        )
        search_var = tk.StringVar(value="")
        ttk.Label(
            filters, text="Здоровье:"
        ).pack(side="left")
        level_box = ttk.Combobox(
            filters,
            textvariable=level_var,
            state="readonly",
            width=20,
            values=(
                "Все состояния",
                "Здоров",
                "Требует внимания",
                "Ограничен",
                "Критично",
            ),
        )
        level_box.pack(
            side="left", padx=(4, 10)
        )
        ttk.Label(
            filters, text="Страна:"
        ).pack(side="left")
        country_box = ttk.Combobox(
            filters,
            textvariable=country_var,
            state="readonly",
            width=20,
            values=("Все страны",),
        )
        country_box.pack(
            side="left", padx=(4, 10)
        )
        ttk.Label(
            filters, text="Поиск:"
        ).pack(side="left")
        search_entry = ttk.Entry(
            filters, textvariable=search_var
        )
        search_entry.pack(
            side="left",
            fill="x",
            expand=True,
            padx=4,
        )

        table_frame = ttk.Frame(root)
        table_frame.pack(
            fill="both", expand=True
        )
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(
            table_frame,
            columns=(
                "phone", "country", "score",
                "health", "spam", "telegram",
                "proxy", "twofa", "adaptation",
                "checked", "reason",
            ),
            show="headings",
            selectmode="extended",
        )
        for name, title, width_value in (
            ("phone", "Телефон", 120),
            ("country", "Страна", 115),
            ("score", "Балл", 55),
            ("health", "Здоровье", 120),
            ("spam", "SpamBot", 115),
            ("telegram", "Telegram", 95),
            ("proxy", "Прокси", 100),
            ("twofa", "2FA", 70),
            ("adaptation", "Адаптация", 160),
            ("checked", "Проверка", 140),
            ("reason", "Причина", 310),
        ):
            tree.heading(name, text=title)
            tree.column(
                name,
                width=width_value,
                minwidth=50,
            )
        sy = ttk.Scrollbar(
            table_frame,
            orient="vertical",
            command=tree.yview,
        )
        sx = ttk.Scrollbar(
            table_frame,
            orient="horizontal",
            command=tree.xview,
        )
        tree.configure(
            yscrollcommand=sy.set,
            xscrollcommand=sx.set,
        )
        tree.grid(
            row=0, column=0, sticky="nsew"
        )
        sy.grid(
            row=0, column=1, sticky="ns"
        )
        sx.grid(
            row=1, column=0, sticky="ew"
        )

        label_to_level = {
            "Здоров": "healthy",
            "Требует внимания": "attention",
            "Ограничен": "restricted",
            "Критично": "critical",
        }
        spam_labels = {
            "clear": "Нет ограничений",
            "limited": "Ограничен",
            "temporary": "Временно",
            "permanent": "Постоянно",
            "unknown": "Не распознано",
            "error": "Ошибка",
            "not_checked": "Не проверен",
        }
        state = {
            "after_id": None,
            "generation": 0,
        }

        def refresh_view():
            state["after_id"] = None
            refresh_started = time.perf_counter()
            state["generation"] += 1
            generation = state["generation"]
            accounts = list(
                self.config_data.get(
                    "accounts", []
                )
            )
            levels = {
                key: 0
                for key in (
                    "healthy",
                    "attention",
                    "restricted",
                    "critical",
                )
            }
            countries = sorted({
                str(
                    item.get("country", "")
                    or "—"
                )
                for item in accounts
            })
            country_box.configure(
                values=["Все страны"] + countries
            )
            if country_var.get() not in (
                ["Все страны"] + countries
            ):
                country_var.set("Все страны")

            for account in accounts:
                result = calculate_account_health(
                    account
                )
                account.update(result)
                levels[
                    result["health_level"]
                ] += 1

            summary_vars["all"].set(
                str(len(accounts))
            )
            for key in levels:
                summary_vars[key].set(
                    str(levels[key])
                )
            summary_vars["unchecked"].set(
                str(sum(
                    1
                    for item in accounts
                    if item.get(
                        "spam_bot_status",
                        "not_checked",
                    )
                    in {
                        "not_checked",
                        "unknown",
                        "error",
                    }
                ))
            )

            day = self.store.event_counts_since(
                24
            )
            week = self.store.event_counts_since(
                24 * 7
            )
            trend_var.set(
                f"За 24 часа: проверок "
                f"{day.get('health_check_completed', 0)}, "
                f"ограничений "
                f"{day.get('spam_restriction_detected', 0)}, "
                f"восстановлений "
                f"{day.get('spam_restriction_cleared', 0)}  ·  "
                f"За 7 дней: проверок "
                f"{week.get('health_check_completed', 0)}, "
                f"ограничений "
                f"{week.get('spam_restriction_detected', 0)}, "
                f"восстановлений "
                f"{week.get('spam_restriction_cleared', 0)}"
            )

            selected_level = label_to_level.get(
                level_var.get(), ""
            )
            selected_country = country_var.get()
            query = (
                search_var.get()
                .strip()
                .casefold()
            )
            rows = []

            for account in sorted(
                accounts,
                key=lambda item: (
                    int(
                        item.get(
                            "health_score", 0
                        )
                        or 0
                    ),
                    str(
                        item.get("phone", "")
                    ),
                ),
            ):
                if (
                    selected_level
                    and account.get(
                        "health_level"
                    )
                    != selected_level
                ):
                    continue
                country = str(
                    account.get(
                        "country", ""
                    )
                    or "—"
                )
                if (
                    selected_country
                    != "Все страны"
                    and country
                    != selected_country
                ):
                    continue
                if query:
                    haystack = " ".join(
                        map(
                            str,
                            (
                                account.get(
                                    "phone", ""
                                ),
                                account.get(
                                    "name", ""
                                ),
                                account.get(
                                    "username", ""
                                ),
                                country,
                                account.get(
                                    "session", ""
                                ),
                            ),
                        )
                    ).casefold()
                    if query not in haystack:
                        continue

                proxy_state = (
                    account.get(
                        "proxy_route_status",
                        "—",
                    )
                    if account.get("proxy_id")
                    else (
                        "Нет"
                        if account.get(
                            "proxy_required"
                        )
                        else "Direct"
                    )
                )
                rows.append((
                    str(account.get("id")),
                    (
                        account.get(
                            "phone", ""
                        ),
                        country,
                        account.get(
                            "health_score", 0
                        ),
                        account.get(
                            "health_label", "—"
                        ),
                        spam_labels.get(
                            account.get(
                                "spam_bot_status"
                            ),
                            "Не проверен",
                        ),
                        (
                            "Ограничен"
                            if account.get(
                                "telegram_restricted"
                            )
                            else "Норма"
                        ),
                        proxy_state,
                        account.get(
                            "twofa_status",
                            "unknown",
                        ),
                        self.adaptation_progress_text(
                            account
                        ),
                        account.get(
                            "last_health_check_at",
                            "—",
                        ),
                        (
                            "; ".join(
                                account.get(
                                    "health_reasons",
                                    [],
                                )
                            )
                            or "Причин для внимания нет"
                        ),
                    ),
                ))

            tree.delete(
                *tree.get_children()
            )

            def insert_chunk(index=0):
                if (
                    generation
                    != state["generation"]
                ):
                    return
                for iid, values in rows[
                    index:index + 60
                ]:
                    try:
                        tree.insert(
                            "",
                            "end",
                            iid=iid,
                            values=values,
                        )
                    except tk.TclError:
                        return
                nxt = index + 60
                if nxt < len(rows):
                    win.after(
                        1,
                        lambda: insert_chunk(
                            nxt
                        ),
                    )
                else:
                    self._ui_perf_end(
                        "health:refresh",
                        refresh_started,
                        f"rows={len(rows)}",
                    )

            insert_chunk()

        def schedule_refresh(delay=90):
            try:
                if state.get("after_id"):
                    win.after_cancel(
                        state["after_id"]
                    )
                state["after_id"] = win.after(
                    max(0, int(delay)),
                    refresh_view,
                )
            except tk.TclError:
                pass

        self._health_analytics_refresh = (
            schedule_refresh
        )
        level_box.bind(
            "<<ComboboxSelected>>",
            lambda _event: schedule_refresh(
                0
            ),
        )
        country_box.bind(
            "<<ComboboxSelected>>",
            lambda _event: schedule_refresh(
                0
            ),
        )
        search_entry.bind(
            "<KeyRelease>",
            lambda _event: schedule_refresh(
                120
            ),
        )

        buttons = ttk.Frame(root)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(
            buttons,
            text="Обновить сводку",
            command=lambda: schedule_refresh(
                0
            ),
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Проверить здоровье всей базы",
            command=lambda: self.run_bulk_health_check(
                automatic=False
            ),
        ).pack(side="left", padx=6)
        ttk.Button(
            buttons,
            text="Проверить SpamBot всей базы",
            command=lambda: self._run_spam_restriction_check(
                list(
                    self.config_data.get(
                        "accounts", []
                    )
                )
            ),
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="⚠️ Проблемы",
            command=lambda: notebook.select(
                1
            ),
        ).pack(side="right")

        # Problems tab.
        problem_header = ttk.Frame(
            problems_root
        )
        problem_header.pack(
            fill="x", pady=(0, 8)
        )
        ttk.Label(
            problem_header,
            text="⚠️ То, что сейчас требует внимания",
            style="Section.TLabel",
        ).pack(side="left")
        ttk.Label(
            problem_header,
            text=(
                "Сеть, proxy, таблицы, очередь, "
                "watchdog и аккаунты со статусом внимания."
            ),
        ).pack(side="left", padx=(12, 0))

        problem_frame = ttk.Frame(
            problems_root
        )
        problem_frame.pack(
            fill="both", expand=True
        )
        problem_frame.rowconfigure(
            0, weight=1
        )
        problem_frame.columnconfigure(
            0, weight=1
        )
        problem_tree = ttk.Treeview(
            problem_frame,
            columns=(
                "severity",
                "source",
                "title",
                "details",
            ),
            show="headings",
            selectmode="browse",
        )
        for column, title, width_value in (
            ("severity", "", 44),
            ("source", "Источник", 125),
            ("title", "Проблема", 300),
            ("details", "Подробности", 600),
        ):
            problem_tree.heading(
                column, text=title
            )
            problem_tree.column(
                column,
                width=width_value,
                minwidth=40,
            )
        problem_scroll = ttk.Scrollbar(
            problem_frame,
            orient="vertical",
            command=problem_tree.yview,
        )
        problem_tree.configure(
            yscrollcommand=problem_scroll.set
        )
        problem_tree.grid(
            row=0,
            column=0,
            sticky="nsew",
        )
        problem_scroll.grid(
            row=0,
            column=1,
            sticky="ns",
        )

        self._problem_center_tree = (
            problem_tree
        )
        self._problem_center_window = win

        problem_buttons = ttk.Frame(
            problems_root
        )
        problem_buttons.pack(
            fill="x", pady=(8, 0)
        )
        ttk.Button(
            problem_buttons,
            text="🔄 Обновить",
            command=self._problem_center_refresh,
        ).pack(side="left")
        ttk.Button(
            problem_buttons,
            text="🩺 Глубокая диагностика",
            command=self.run_deep_diagnostics,
        ).pack(side="left", padx=6)
        ttk.Button(
            problem_buttons,
            text="🛠 Режим обслуживания",
            command=self.toggle_maintenance_mode,
        ).pack(side="left", padx=6)
        ttk.Button(
            problem_buttons,
            text="Перейти к здоровью",
            command=lambda: notebook.select(
                0
            ),
        ).pack(side="right")

        def tab_changed(_event=None):
            try:
                selected = notebook.index(
                    notebook.select()
                )
            except tk.TclError:
                return
            if selected == 1:
                self._problem_center_refresh()

        notebook.bind(
            "<<NotebookTabChanged>>",
            tab_changed,
            add="+",
        )

        def close_health():
            if state.get("after_id"):
                try:
                    win.after_cancel(
                        state["after_id"]
                    )
                except tk.TclError:
                    pass
                state["after_id"] = None
            if (
                self._problem_center_after_id
                is not None
            ):
                try:
                    self.after_cancel(
                        self._problem_center_after_id
                    )
                except Exception:
                    pass
                self._problem_center_after_id = None
            try:
                win.withdraw()
            except tk.TclError:
                self._health_analytics_window = None
                self._problem_center_window = None
                self._problem_center_tree = None

        win.protocol(
            "WM_DELETE_WINDOW",
            close_health,
        )

        try:
            notebook.select(
                1
                if initial_tab == "problems"
                else 0
            )
        except tk.TclError:
            pass

        win.after(1, refresh_view)
        if initial_tab == "problems":
            win.after(
                5,
                self._problem_center_refresh,
            )
        self._ui_perf_end(
            "health:shell", started
        )
        return win

    def _is_cleanup_candidate(acc, include_requires_login=False):
        status = str(acc.get("status", ""))
        terminal_prefixes = (
            "🔴 Сессия отозвана",
            "🔴 Сессия истекла",
            "🔴 Аккаунт деактивирован",
            "🔴 Аккаунт удалён",
        )
        if status.startswith(terminal_prefixes):
            return True
        return include_requires_login and status.startswith("🔴 Требуется вход")

    def _get_cleanup_candidates(self, include_requires_login=False):
        result = []
        seen_sessions = set()
        for acc in self.config_data.get("accounts", []):
            session_name = str(acc.get("session", ""))
            unique_key = session_name or str(acc.get("id", ""))
            if unique_key in seen_sessions or not self._is_cleanup_candidate(acc, include_requires_login):
                continue
            seen_sessions.add(unique_key)
            result.append(acc)
        return result

    @staticmethod
    async def _wait_background_future(future, timeout=30):
        if future is None or future.done():
            return
        await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)

    async def _stop_background_for_maintenance(self, operation_name):
        futures = []
        if self._safe_mode_running:
            self._safe_mode_stop_requested = True
            if self._safe_mode_future is not None:
                futures.append(self._safe_mode_future)
        if self.auth._ai_responder_running:
            self.auth.stop_ai_responder(silent=True)
            if self.auth._ai_responder_future is not None:
                futures.append(self.auth._ai_responder_future)
        seen = set()
        for future in futures:
            future_id = id(future)
            if future_id in seen:
                continue
            seen.add(future_id)
            await self._wait_background_future(future)
        await self.auth.release_all_clients()

    async def _pause_background_for_cleanup(self):
        try:
            await self._stop_background_for_maintenance("обслуживанием базы")
        except Exception as exc:
            self.log(f"❌ Не удалось безопасно поставить фоновые функции на паузу: {exc}")
            if not self._closing:
                self.after(0, lambda: messagebox.showerror(
                    "Обслуживание не запущено",
                    "Не удалось закрыть все соединения с session. Автопилот будет восстановлен."
                ))
                self.after(0, self._resume_background_after_cleanup)
            return

        if not self._closing:
            self.after(0, self._start_cleanup_health_check)

    def _start_cleanup_health_check(self):
        if self._closing:
            return
        if getattr(self, "_health_check_running", False):
            self.after(500, self._start_cleanup_health_check)
            return
        self.log("🩺 Фоновые функции приостановлены. Запускается проверка всей базы...")
        started = self.run_bulk_health_check(
            automatic=False,
            on_complete=self._on_cleanup_health_check_complete
        )
        if not started:
            self._resume_background_after_cleanup()

    def _on_cleanup_health_check_complete(self, success):
        if self._closing:
            return
        if not success:
            messagebox.showerror(
                "Проверка не завершена",
                "Очистка отменена: не удалось закончить проверку session. Автопилот восстановлен."
            )
            self._resume_background_after_cleanup()
            return
        self._maintenance_diagnostics_report = self.run_diagnostics(silent=True)
        self._show_cleanup_review_dialog()

    def _resume_background_after_cleanup(self):
        if not self._cleanup_pause_active:
            return
        resume_safe_mode = bool(self._cleanup_resume_safe_mode)
        resume_standalone_ai = bool(self._cleanup_resume_ai)
        self._cleanup_pause_active = False
        self._cleanup_resume_safe_mode = False
        self._cleanup_resume_ai = False
        if self._closing:
            return

        self._update_autorun_ui()
        safe_started = False
        if resume_safe_mode:
            safe_started = self.start_safe_automation(
                silent=True,
                skip_initial_health_check=True
            )
        if resume_standalone_ai and (
            not safe_started or not self.config_data.get("safe_mode_auto_ai", True)
        ):
            self.auth.start_ai_responder(silent=True)
        if resume_safe_mode or resume_standalone_ai:
            self.log("▶ Фоновый режим автоматически восстановлен после обслуживания базы.")

    def _blocking_maintenance_task(self):
        checks = (
            ("_health_check_running", "проверка базы"),
            ("_spam_check_running", "проверка SpamBot"),
            ("_cleanup_pause_running", "подготовка обслуживания"),
            ("_cleanup_sessions_running", "очистка session"),
            ("_restore_quarantine_running", "восстановление из Корзины"),
            ("_packaging_running", "ручное оформление"),
            ("_profile_maintenance_running", "изменение профилей"),
            ("_twofa_running", "установка 2FA"),
            ("_export_running", "экспорт"),
            ("_tdata_import_running", "импорт TData"),
            ("_proxy_test_running", "проверка прокси"),
            ("_proxy_routes_running", "проверка IP аккаунтов"),
            ("_proxy_rotation_running", "ротация мобильного прокси"),
            ("_backup_running", "резервная копия"),
            ("_storage_retention_running", "автоочистка хранилища"),
        )
        for flag_name, label in checks:
            if getattr(self, flag_name, False):
                return label
        return ""

    def check_and_review_unavailable_sessions(self):
        if self._cleanup_pause_active:
            return messagebox.showinfo("Обслуживание выполняется", "Текущая операция ещё не завершена.")
        if self._export_pause_active:
            return messagebox.showinfo("Экспорт выполняется", "Дождитесь завершения экспорта.")
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")

        safe_was_running = bool(self._safe_mode_running)
        ai_was_running = bool(self.auth._ai_responder_running)
        self._cleanup_resume_safe_mode = safe_was_running
        self._cleanup_resume_ai = ai_was_running and (
            not safe_was_running or not self._safe_mode_started_ai
        )
        self._cleanup_pause_active = True
        self._maintenance_diagnostics_report = None
        self._update_autorun_ui()
        self.log("⏸ Обслуживание базы временно приостанавливает фоновые функции...")
        started = self._submit_unique_background(
            "_cleanup_pause_running", "подготовка обслуживания базы",
            self._pause_background_for_cleanup()
        )
        if not started:
            self._resume_background_after_cleanup()

    def _show_cleanup_review_dialog(self):
        win = self._create_toplevel()
        win.title("Недоступные аккаунты")
        self._size_dialog(win, width_ratio=0.72, height_ratio=0.76, max_width=1240, max_height=860, min_width=960, min_height=680)
        self._set_adaptive_minsize(win, 780, 520)
        win.transient(self)
        win.focus_set()
        win.grab_set()

        root = ttk.Frame(win, padding=16)
        root.pack(fill="both", expand=True)
        ttk.Label(
            root, text="Проверка завершена", style="Title.TLabel"
        ).pack(anchor="w")
        ttk.Label(
            root,
            text="Выберите безопасное действие для аккаунтов, которые больше не могут подключиться.",
            wraplength=850,
        ).pack(anchor="w", pady=(2, 10))

        accounts = list(self.config_data.get("accounts", []))
        valid_count = sum(1 for acc in accounts if str(acc.get("status", "")).startswith("🟢"))
        limited_count = sum(1 for acc in accounts if str(acc.get("status", "")).startswith("🟡"))
        technical_count = sum(1 for acc in accounts if str(acc.get("status", "")).startswith("🟠"))
        red_count = sum(1 for acc in accounts if str(acc.get("status", "")).startswith("🔴"))
        diagnostic_issues = list((self._maintenance_diagnostics_report or {}).get("issues", []))
        summary = ttk.LabelFrame(root, text="Сводка", padding=(10, 7))
        summary.pack(fill="x")
        ttk.Label(
            summary,
            text=(
                f"Всего: {len(accounts)}     Здоровы: {valid_count}     "
                f"Ограничения: {limited_count}     Временные ошибки: {technical_count}     "
                f"Недоступны: {red_count}"
            ),
            style="Section.TLabel",
        ).pack(anchor="w")
        if diagnostic_issues:
            ttk.Label(
                summary,
                text="Локальная диагностика: " + "; ".join(diagnostic_issues),
                wraplength=830,
            ).pack(anchor="w", pady=(4, 0))

        ttk.Label(
            root,
            text=(
                "В список ниже не входят FloodWait, PeerFlood, ошибки сети, прокси или API — "
                "такие аккаунты нельзя удалять автоматически."
            ),
            wraplength=850,
        ).pack(anchor="w", pady=(8, 2))

        include_login_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            root,
            text="Показывать также «Требуется вход» — сначала рекомендуется попробовать войти повторно",
            variable=include_login_var
        ).pack(anchor="w", pady=(2, 7))

        candidates_frame = ttk.LabelFrame(root, text="Аккаунты для очистки", padding=6)
        candidates_frame.pack(fill="both", expand=True)
        candidates_frame.rowconfigure(0, weight=1)
        candidates_frame.columnconfigure(0, weight=1)
        preview = ttk.Treeview(
            candidates_frame,
            columns=("phone", "country", "status", "session"),
            show="headings",
            selectmode="none",
        )
        for column, title, width, stretch in (
            ("phone", "Телефон", 145, False),
            ("country", "Страна", 120, False),
            ("status", "Причина", 250, True),
            ("session", "Session", 310, True),
        ):
            preview.heading(column, text=title)
            preview.column(column, width=width, minwidth=90, stretch=stretch)
        preview_y = ttk.Scrollbar(candidates_frame, orient="vertical", command=preview.yview)
        preview_x = ttk.Scrollbar(candidates_frame, orient="horizontal", command=preview.xview)
        preview.configure(yscrollcommand=preview_y.set, xscrollcommand=preview_x.set)
        preview.grid(row=0, column=0, sticky="nsew")
        preview_y.grid(row=0, column=1, sticky="ns")
        preview_x.grid(row=1, column=0, sticky="ew")
        self._register_mousewheel_target(preview)

        footer = ttk.Frame(root)
        footer.pack(fill="x", pady=(7, 0))
        count_var = tk.StringVar()
        ttk.Label(footer, textvariable=count_var, style="Section.TLabel").pack(side="left")
        ttk.Label(
            footer,
            text="Корзина восстанавливается. Удаление навсегда — нет.",
        ).pack(side="right")

        def refresh_preview(*_):
            candidates = self._get_cleanup_candidates(bool(include_login_var.get()))
            preview.delete(*preview.get_children())
            for index, acc in enumerate(candidates):
                preview.insert("", "end", iid=f"candidate_{index}", values=(
                    acc.get("phone") or "номер не определён",
                    acc.get("country") or "—",
                    acc.get("status") or "—",
                    acc.get("session") or "—",
                ))
            count_var.set(f"Найдено для очистки: {len(candidates)}")

        include_login_var.trace_add("write", refresh_preview)
        refresh_preview()

        closed = False

        def cancel_cleanup():
            nonlocal closed
            if closed:
                return
            closed = True
            if win.winfo_exists():
                win.destroy()
            self._resume_background_after_cleanup()

        win.protocol("WM_DELETE_WINDOW", cancel_cleanup)

        buttons = ttk.Frame(root)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Закрыть", command=cancel_cleanup).pack(side="right", padx=(6, 0))

        def move_to_trash():
            nonlocal closed
            include_requires_login = bool(include_login_var.get())
            candidates = self._get_cleanup_candidates(include_requires_login)
            if not candidates:
                return messagebox.showinfo("Готово", "Аккаунтов для очистки нет.", parent=win)
            if not messagebox.askyesno(
                "Переместить в Корзину?",
                f"Аккаунтов: {len(candidates)}\n\n"
                "Они исчезнут из основного списка, но их Session можно восстановить из Корзины.",
                parent=win
            ):
                return
            closed = True
            win.destroy()
            started = self._submit_unique_background(
                "_cleanup_sessions_running", "очистка недоступных session",
                self._quarantine_accounts(candidates, include_requires_login)
            )
            if not started:
                self._resume_background_after_cleanup()

        ttk.Button(
            buttons, text="В Корзину", style="Accent.TButton", command=move_to_trash
        ).pack(side="left")

        def delete_permanently():
            nonlocal closed
            include_requires_login = bool(include_login_var.get())
            candidates = self._get_cleanup_candidates(include_requires_login)
            if not candidates:
                return messagebox.showinfo("Готово", "Аккаунтов для удаления нет.", parent=win)
            if not messagebox.askyesno(
                "Удалить навсегда?",
                f"Будут безвозвратно удалены записи и файлы Session: {len(candidates)}.\n\n"
                "Отменить это действие и восстановить данные из Корзины будет невозможно.",
                icon="warning",
                parent=win,
            ):
                return
            closed = True
            win.destroy()
            started = self._submit_unique_background(
                "_cleanup_sessions_running", "безвозвратное удаление недоступных session",
                self._delete_unavailable_accounts_permanently(candidates, include_requires_login),
            )
            if not started:
                self._resume_background_after_cleanup()

        ttk.Button(
            buttons, text="Удалить навсегда…", command=delete_permanently
        ).pack(side="left", padx=6)

    async def _delete_unavailable_accounts_permanently(self, candidates, include_requires_login):
        try:
            await self._delete_unavailable_accounts_permanently_impl(
                candidates, include_requires_login
            )
        finally:
            if not self._closing:
                self.after(0, self._resume_background_after_cleanup)

    async def _delete_unavailable_accounts_permanently_impl(
        self, candidates, include_requires_login
    ):
        original_accounts = list(self.config_data.get("accounts", []))
        candidate_ids = {str(acc.get("id", "")) for acc in candidates}
        candidate_sessions = {str(acc.get("session", "")) for acc in candidates if acc.get("session")}
        affected = [
            acc for acc in original_accounts
            if (
                str(acc.get("id", "")) in candidate_ids
                or str(acc.get("session", "")) in candidate_sessions
            ) and self._is_cleanup_candidate(acc, include_requires_login)
        ]
        affected_ids = {str(acc.get("id", "")) for acc in affected}
        affected_by_session = {}
        for acc in affected:
            affected_by_session.setdefault(str(acc.get("session", "")), []).append(acc)

        pending_dir = QUARANTINE_DIR / f".delete_pending_{uuid.uuid4().hex}"
        pending_dir.mkdir(parents=True, exist_ok=False)
        manifest_path = pending_dir / "manifest.json"
        manifest = {
            "version": 3,
            "kind": "unavailable_delete",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "accounts": [dict(item) for item in affected],
            "records": [],
        }
        save_json(manifest_path, manifest)
        staged_records = []
        successful_ids = set()
        failures = []
        try:
            for session_name, grouped_accounts in affected_by_session.items():
                representative = grouped_accounts[0]
                try:
                    if session_name:
                        await self.auth.release_account_client(session_name)
                    shared_active = any(
                        str(acc.get("session", "")) == session_name
                        and str(acc.get("id", "")) not in affected_ids
                        for acc in original_accounts
                    )
                    if session_name and not shared_active:
                        try:
                            record = await asyncio.to_thread(
                                self._move_account_to_quarantine_sync,
                                representative,
                                pending_dir,
                            )
                            record["accounts"] = [dict(item) for item in grouped_accounts]
                            staged_records.append(record)
                            manifest["records"] = staged_records
                            save_json(manifest_path, manifest)
                        except FileNotFoundError:
                            pass
                    successful_ids.update(str(acc.get("id", "")) for acc in grouped_accounts)
                except Exception as exc:
                    failures.extend(grouped_accounts)
                    self.log(
                        f"⚠️ [{representative.get('phone')}] Безвозвратное удаление не выполнено: {exc}"
                    )

            if successful_ids:
                self.config_data["accounts"] = [
                    acc for acc in original_accounts
                    if str(acc.get("id", "")) not in successful_ids
                ]
                try:
                    self.persist_config(create_snapshot=True)
                    (pending_dir / "COMMIT_READY").write_text(
                        time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8"
                    )
                except Exception:
                    self.config_data["accounts"] = original_accounts
                    for record in reversed(staged_records):
                        try:
                            await asyncio.to_thread(
                                self._restore_record_files_sync, record, pending_dir
                            )
                        except Exception:
                            pass
                    try:
                        self.persist_config(create_snapshot=True)
                    except Exception:
                        pass
                    raise
        finally:
            # Uncommitted journal must survive even when there were no files to move:
            # its logical account snapshot is what lets startup recovery restore DB rows.
            if (pending_dir / "COMMIT_READY").exists() or not successful_ids:
                await asyncio.to_thread(shutil.rmtree, pending_dir, True)

        deleted_count = len(successful_ids)
        self.audit_event(
            "unavailable_accounts_deleted_permanently",
            details={
                "count": deleted_count,
                "failures": len(failures),
                "include_requires_login": bool(include_requires_login),
            },
        )
        self.log(f"🗑 Навсегда удалено аккаунтов: {deleted_count}; ошибок: {len(failures)}.")
        self.after(0, self.refresh_accounts)
        self.after(0, lambda: messagebox.showinfo(
            "Удаление завершено",
            f"Удалено навсегда: {deleted_count}\nНе удалено из-за ошибок: {len(failures)}",
        ))

    @staticmethod
    def _session_artifact_paths(session_name):
        return session_artifact_paths(session_name)

    @classmethod
    def _move_account_to_quarantine_sync(cls, acc, batch_dir):
        session_name = str(acc.get("session", ""))
        sources = [path for path in cls._session_artifact_paths(session_name) if path.is_file()]
        if not sources:
            raise FileNotFoundError("Файлы session не найдены; запись оставлена в базе")
        account_dir = batch_dir / f"{Path(session_name).name}_{uuid.uuid4().hex[:8]}"
        account_dir.mkdir(parents=True, exist_ok=False)
        moved = []
        try:
            for source in sources:
                destination = account_dir / source.name
                shutil.move(str(source), str(destination))
                moved.append((source, destination))
        except Exception:
            for source, destination in reversed(moved):
                if destination.exists() and not source.exists():
                    shutil.move(str(destination), str(source))
            raise
        cls._remove_empty_session_parents(sources[0])
        return {
            "account": dict(acc),
            "directory": account_dir.name,
            "files": [destination.name for _, destination in moved],
            "quarantined_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }

    @staticmethod
    def _restore_record_files_sync(record, batch_dir):
        account = record.get("account", {})
        session_name = str(account.get("session", ""))
        allowed_destinations = {path.name: path for path in App._session_artifact_paths(session_name)}
        source_dir_name = str(record.get("directory", ""))
        if not source_dir_name or source_dir_name != Path(source_dir_name).name:
            raise ValueError("Некорректный путь Корзины")
        source_dir = batch_dir / source_dir_name
        file_names = [str(name) for name in record.get("files", [])]
        pairs = []
        for file_name in file_names:
            if file_name not in allowed_destinations:
                raise ValueError("Неожиданный файл в Корзине")
            source = source_dir / file_name
            destination = allowed_destinations[file_name]
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if source.exists():
                    return False, "Файл с таким именем уже существует"
                continue
            if source.is_file():
                pairs.append((source, destination))

        if not pairs:
            if file_names and all(allowed_destinations[name].exists() for name in file_names):
                return True, "уже восстановлено"
            return False, "В Корзине нет файлов для восстановления"

        moved = []
        try:
            for source, destination in pairs:
                shutil.move(str(source), str(destination))
                moved.append((source, destination))
        except Exception:
            for source, destination in reversed(moved):
                if destination.exists() and not source.exists():
                    shutil.move(str(destination), str(source))
            raise
        return True, ""

    @staticmethod
    def _return_record_files_to_quarantine_sync(record, batch_dir):
        account = record.get("account", {})
        session_name = str(account.get("session", ""))
        destinations = {path.name: path for path in App._session_artifact_paths(session_name)}
        source_dir_name = str(record.get("directory", ""))
        if not source_dir_name or source_dir_name != Path(source_dir_name).name:
            raise ValueError("Некорректный путь Корзины")
        source_dir = batch_dir / source_dir_name
        source_dir.mkdir(parents=True, exist_ok=True)
        moved = []
        try:
            for file_name in [str(name) for name in record.get("files", [])]:
                current = destinations.get(file_name)
                target = source_dir / file_name
                if current and current.is_file() and not target.exists():
                    shutil.move(str(current), str(target))
                    moved.append((current, target))
        except Exception:
            for current, target in reversed(moved):
                if target.exists() and not current.exists():
                    current.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(target), str(current))
            raise

    async def _quarantine_accounts(self, candidates, include_requires_login):
        try:
            await self._quarantine_accounts_impl(candidates, include_requires_login)
        finally:
            if not self._closing:
                self.after(0, self._resume_background_after_cleanup)

    async def _quarantine_accounts_impl(self, candidates, include_requires_login):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_dir = QUARANTINE_DIR / f"cleanup_{stamp}_{uuid.uuid4().hex[:6]}"
        records = []
        failures = []
        original_accounts = list(self.config_data.get("accounts", []))
        batch_dir.mkdir(parents=True, exist_ok=False)
        manifest_path = batch_dir / "manifest.json"
        manifest = {
            "version": 2,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "include_requires_login": bool(include_requires_login),
            "state": "staging",
            "records": records,
        }
        save_json(manifest_path, manifest)

        for acc in candidates:
            try:
                duplicates = [
                    item for item in original_accounts
                    if str(item.get("session", "")) == str(acc.get("session", ""))
                ]
                if len(duplicates) > 1:
                    raise RuntimeError(
                        "В базе несколько записей с одной Session; сначала устраните дубликат"
                    )
                await self.auth.release_account_client(str(acc.get("session", "")))
                record = await asyncio.to_thread(self._move_account_to_quarantine_sync, acc, batch_dir)
                records.append(record)
                save_json(manifest_path, manifest)
            except Exception as exc:
                failures.append(acc)
                self.log(f"⚠️ [{acc.get('phone')}] Не удалось переместить session: {exc}")

        if not records:
            self.log("🧹 Ни одна session не была перемещена.")
            await asyncio.to_thread(shutil.rmtree, batch_dir, True)
            self.after(0, lambda: messagebox.showwarning("Очистка", "Не удалось переместить ни одной session."))
            return

        save_json(manifest_path, manifest)
        try:
            os.chmod(manifest_path, 0o600)
        except OSError:
            pass

        removed_ids = {str(record["account"].get("id", "")) for record in records}
        removed_sessions = {str(record["account"].get("session", "")) for record in records}
        try:
            self.config_data["accounts"] = [
                acc for acc in original_accounts
                if str(acc.get("id", "")) not in removed_ids
                and str(acc.get("session", "")) not in removed_sessions
            ]
            self.persist_config()
            manifest["state"] = "committed"
            save_json(manifest_path, manifest)
        except Exception:
            self.config_data["accounts"] = original_accounts
            for record in reversed(records):
                try:
                    await asyncio.to_thread(self._restore_record_files_sync, record, batch_dir)
                except Exception:
                    pass
            try:
                self.persist_config(create_snapshot=True)
                manifest["state"] = "rolled_back"
                save_json(manifest_path, manifest)
            except Exception:
                pass
            raise

        self.audit_event(
            "sessions_quarantined",
            details={"count": len(records), "include_requires_login": bool(include_requires_login)}
        )
        await self._apply_storage_retention_async()
        self.log(f"🧹 В Корзину перемещено Session: {len(records)}; ошибок: {len(failures)}.")
        self.after(0, self.refresh_accounts)
        self.after(0, lambda: messagebox.showinfo(
            "Перемещение завершено",
            f"Перемещено в Корзину: {len(records)}\nОшибок: {len(failures)}"
        ))

    def restore_last_quarantine(self):
        if self._cleanup_pause_active or self._export_pause_active:
            return messagebox.showinfo(
                "Фоновая операция",
                "Сначала завершите обслуживание базы или экспорт."
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return messagebox.showinfo("Задача выполняется", f"Сначала завершите: {blocking_task}.")
        manifests = sorted(QUARANTINE_DIR.glob("cleanup_*/manifest.json"), reverse=True)
        selected = None
        for manifest_path in manifests:
            try:
                with open(manifest_path, "r", encoding="utf-8") as manifest_file:
                    manifest = json.load(manifest_file)
                pending = [
                    record for record in manifest.get("records", [])
                    if not record.get("restored_at") and not record.get("restore_skipped_at")
                ]
                if pending:
                    selected = (manifest_path, manifest, pending)
                    break
            except Exception:
                continue
        if not selected:
            return messagebox.showinfo("Корзина", "В Корзине нет аккаунтов для восстановления.")

        manifest_path, manifest, pending = selected
        if not messagebox.askyesno(
            "Восстановить из Корзины?",
            f"Будет восстановлена последняя группа.\nАккаунтов: {len(pending)}\n\n"
            "После восстановления они получат статус «Не проверен»."
        ):
            return
        self._submit_unique_background(
            "_restore_quarantine_running", "восстановление из Корзины",
            self._restore_quarantine_batch(manifest_path, manifest)
        )

    async def _restore_quarantine_batch(self, manifest_path, manifest):
        batch_dir = manifest_path.parent
        existing_sessions = {
            str(acc.get("session", "")) for acc in self.config_data.get("accounts", [])
        }
        restored = 0
        skipped = 0
        for record in manifest.get("records", []):
            if record.get("restored_at"):
                continue
            account = dict(record.get("account", {}))
            session_name = str(account.get("session", ""))
            if not session_name or session_name in existing_sessions:
                skipped += 1
                record["restore_skipped_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                record["restore_skip_reason"] = "session already exists or name is empty"
                continue
            try:
                success, reason = await asyncio.to_thread(self._restore_record_files_sync, record, batch_dir)
                if not success:
                    skipped += 1
                    record["restore_skipped_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    record["restore_skip_reason"] = reason
                    self.log(f"⚠️ [{account.get('phone')}] Восстановление пропущено: {reason}")
                    continue
                account["status"] = "⚪ Не проверен"
                account["outbound_paused"] = True
                account["outbound_pause_reason"] = "SessionError"
                account["manual_review_required"] = True
                account["lifecycle_stage"] = "review"
                self.config_data.setdefault("accounts", []).append(account)
                try:
                    self.persist_config(create_snapshot=True)
                except Exception:
                    self.config_data["accounts"] = [
                        item for item in self.config_data.get("accounts", [])
                        if str(item.get("id", "")) != str(account.get("id", ""))
                    ]
                    await asyncio.to_thread(
                        self._return_record_files_to_quarantine_sync, record, batch_dir
                    )
                    raise
                existing_sessions.add(session_name)
                record["restored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                save_json(manifest_path, manifest)
                restored += 1
            except Exception as exc:
                skipped += 1
                self.log(f"⚠️ [{account.get('phone')}] Ошибка восстановления: {exc}")

        save_json(manifest_path, manifest)
        self.audit_event("sessions_restored_from_quarantine", details={"count": restored, "skipped": skipped})
        self.log(f"↩ Из Корзины восстановлено: {restored}; пропущено: {skipped}.")
        self.after(0, self.refresh_accounts)
        self.after(0, lambda: messagebox.showinfo(
            "Восстановление завершено",
            f"Восстановлено: {restored}\nПропущено: {skipped}\n\n"
            "Теперь запустите проверку всей базы."
        ))

    def _account_sheet_account_snapshots(self, accounts=None):
        source = list(self.config_data.get("accounts", []) if accounts is None else accounts)
        snapshots = []
        for account in source:
            if not isinstance(account, dict):
                continue
            item = deepcopy(account)
            item["_sheet_folder"] = ACCOUNT_FOLDERS.get(
                account.get("folder"), account.get("folder", "")
            )
            item["_sheet_state"] = ACCOUNT_STATES.get(
                account.get("operator_state"), account.get("operator_state", "")
            )
            item["_sheet_stage"] = self.lifecycle_label(account.get("lifecycle_stage"))
            try:
                item["_sheet_age_days"] = self.account_age_days(account)
            except Exception:
                item["_sheet_age_days"] = ""
            item["_sheet_health"] = (
                f"{int(account.get('health_score', 0) or 0)} · "
                f"{account.get('health_label', '—')}"
            )
            proxy = self.auth.proxy_by_id(account.get("proxy_id")) if hasattr(self, "auth") else None
            if proxy:
                item["_sheet_proxy"] = str(
                    proxy.get("name") or proxy.get("host") or account.get("proxy", "") or ""
                )
            else:
                item["_sheet_proxy"] = str(account.get("proxy", "") or "")
            item["_sheet_export"] = self.account_export_label(account)
            snapshots.append(item)
        return snapshots

    def _deferred_startup_history_index(self):
        """Startup indexing that is not needed for the first visible frame."""
        if self._closing:
            return
        self._capture_account_sheet_ledger()
        self._capture_account_sheet_quarantine_history()

    def _capture_account_sheet_ledger(self, accounts=None):
        if not hasattr(self, "account_sheet_sync"):
            return False
        snapshots = self._account_sheet_account_snapshots(accounts)
        include_passwords = bool(
            self.config_data.get("account_sheet_include_passwords", False)
        )
        return self.account_sheet_sync.capture_accounts(
            snapshots,
            include_passwords=include_passwords,
        )

    def _capture_account_sheet_quarantine_history(self):
        if not hasattr(self, "account_sheet_sync") or not QUARANTINE_DIR.exists():
            return 0
        include_passwords = bool(
            self.config_data.get("account_sheet_include_passwords", False)
        )
        imported = 0
        for manifest_path in QUARANTINE_DIR.glob("*/manifest.json"):
            try:
                payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            default_removed_at = str(payload.get("created_at", "") or "")
            records = payload.get("records", [])
            if isinstance(records, list):
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    account = record.get("account")
                    if not isinstance(account, dict):
                        continue
                    removed_at = str(
                        record.get("quarantined_at")
                        or record.get("deleted_at")
                        or default_removed_at
                        or time.strftime("%Y-%m-%d %H:%M:%S")
                    )
                    imported += self.account_sheet_sync.capture_historical_accounts(
                        [account],
                        include_passwords=include_passwords,
                        removed_at=removed_at,
                    )
            accounts = payload.get("accounts", [])
            if isinstance(accounts, list):
                imported += self.account_sheet_sync.capture_historical_accounts(
                    [item for item in accounts if isinstance(item, dict)],
                    include_passwords=include_passwords,
                    removed_at=default_removed_at,
                )
        if imported:
            self.log(f"📊 В историю таблицы добавлено старых аккаунтов: {imported}.")
        return imported

    def _account_sheet_settings_snapshot(self):
        return {
            "excel_enabled": bool(self.config_data.get("account_sheet_excel_enabled", False)),
            "excel_path": str(self.config_data.get("account_sheet_excel_path", "") or ""),
            "excel_sheet_name": str(self.config_data.get("account_sheet_excel_sheet_name", "Аккаунты") or "Аккаунты"),
            "google_enabled": bool(self.config_data.get("account_sheet_google_enabled", False)),
            "google_credentials_path": str(self.config_data.get("account_sheet_google_credentials_path", "") or ""),
            "google_url": str(self.config_data.get("account_sheet_google_url", "") or ""),
            "google_worksheet": str(self.config_data.get("account_sheet_google_worksheet", "Аккаунты") or "Аккаунты"),
        }

    def _sheet_targets_enabled(self):
        return bool(
            self.config_data.get("account_sheet_excel_enabled", False)
            or self.config_data.get("account_sheet_google_enabled", False)
        )

    def _queue_account_sheet_live_sync(self, delay_seconds=None, force=False):
        if self._closing:
            return
        if not bool(self.config_data.get("account_sheet_sync_enabled", True)):
            return
        if not self._sheet_targets_enabled():
            return
        if not force and not bool(
            self.config_data.get("account_sheet_live_sync_enabled", True)
        ):
            return

        if self._account_sheet_live_after_id is not None:
            try:
                self.after_cancel(self._account_sheet_live_after_id)
            except Exception:
                pass
            self._account_sheet_live_after_id = None

        if delay_seconds is None:
            try:
                delay_seconds = max(
                    1,
                    min(
                        60,
                        int(
                            float(
                                self.config_data.get(
                                    "account_sheet_live_sync_delay_seconds", 3
                                )
                                or 3
                            )
                        ),
                    ),
                )
            except (TypeError, ValueError):
                delay_seconds = 3

        self._account_sheet_live_after_id = self.after(
            max(1, int(float(delay_seconds) * 1000)),
            lambda: self._run_account_sheet_sync(manual=False),
        )

    def _reschedule_account_sheet_sync(self, initial=False):
        """Periodic fallback in case an event-driven update was missed."""
        if self._account_sheet_sync_after_id is not None:
            try:
                self.after_cancel(self._account_sheet_sync_after_id)
            except Exception:
                pass
            self._account_sheet_sync_after_id = None
        if self._closing or not bool(
            self.config_data.get("account_sheet_sync_enabled", True)
        ):
            return
        if not self._sheet_targets_enabled():
            return
        try:
            minutes = max(
                1,
                min(
                    1440,
                    int(
                        self.config_data.get(
                            "account_sheet_sync_interval_minutes", 5
                        )
                        or 5
                    ),
                ),
            )
        except (TypeError, ValueError):
            minutes = 5

        delay_ms = 15000 if initial else minutes * 60 * 1000
        self._account_sheet_sync_after_id = self.after(
            delay_ms,
            lambda: self._run_account_sheet_sync(manual=False),
        )

    def _run_account_sheet_sync(self, manual=False):
        self._account_sheet_sync_after_id = None
        self._account_sheet_live_after_id = None
        if self._closing:
            return
        if self._account_sheet_sync_running:
            self._account_sheet_sync_pending = True
            if manual:
                messagebox.showinfo(
                    "Таблица аккаунтов",
                    "Синхронизация уже выполняется. Новые изменения отправятся сразу после неё.",
                    parent=self._account_sheet_window or self,
                )
            return
        settings = self._account_sheet_settings_snapshot()
        if not settings["excel_enabled"] and not settings["google_enabled"]:
            if manual:
                messagebox.showwarning(
                    "Таблица аккаунтов",
                    "Сначала включите Excel или Google Sheets.",
                    parent=self._account_sheet_window or self,
                )
            self._reschedule_account_sheet_sync(initial=False)
            return

        try:
            self._capture_account_sheet_ledger()
        except Exception as exc:
            if manual:
                messagebox.showerror("Таблица аккаунтов", str(exc), parent=self._account_sheet_window or self)
            return

        self._account_sheet_sync_running = True
        if manual:
            self.log("📊 Синхронизация таблицы аккаунтов запущена…")

        async def task():
            try:
                results = await asyncio.to_thread(self.account_sheet_sync.sync_targets, settings)
            except Exception as exc:
                error = str(exc)
                def failed():
                    self._account_sheet_sync_running = False
                    self._account_sheet_last_error = error
                    self.log(f"❌ Таблица аккаунтов: {error}")
                    self._notify_desktop("Ошибка синхронизации таблицы", error)
                    pending = self._account_sheet_sync_pending
                    self._account_sheet_sync_pending = False
                    if pending:
                        self._queue_account_sheet_live_sync(delay_seconds=1, force=True)
                    else:
                        self._reschedule_account_sheet_sync(initial=False)
                    if manual and not self._closing:
                        messagebox.showerror(
                            "Таблица аккаунтов",
                            error,
                            parent=self._account_sheet_window or self,
                        )
                self.after(0, failed)
                return

            def finished():
                self._account_sheet_sync_running = False
                self._account_sheet_last_success_at = time.strftime("%Y-%m-%d %H:%M:%S")
                self._account_sheet_last_error = ""
                labels = []
                errors = []
                for result in results:
                    target = result.get("target")
                    if result.get("error"):
                        label = "Excel" if target == "excel" else "Google Sheets"
                        errors.append(f"{label}: {result.get('error')}")
                    elif target == "excel":
                        changed = int(result.get("changed_rows", 0) or 0)
                        labels.append(
                            f"Excel: {result.get('rows', 0)} строк, изменено {changed}"
                        )
                    elif target == "google":
                        changed = int(result.get("changed_rows", 0) or 0)
                        labels.append(
                            f"Google Sheets: {result.get('rows', 0)} строк, изменено {changed}"
                        )
                summary = "; ".join(labels) or "Нет успешных направлений"
                if labels and (manual or any("изменено 0" not in item for item in labels)):
                    self.log(f"✅ Таблица аккаунтов обновлена. {summary}.")
                for error in errors:
                    self.log(f"⚠️ Таблица аккаунтов: {error}")
                pending = self._account_sheet_sync_pending
                self._account_sheet_sync_pending = False
                if pending:
                    self._queue_account_sheet_live_sync(delay_seconds=1, force=True)
                else:
                    self._reschedule_account_sheet_sync(initial=False)
                if manual and not self._closing:
                    if errors:
                        messagebox.showwarning(
                            "Таблица аккаунтов",
                            f"{summary}.\n\nОшибки:\n" + "\n".join(errors),
                            parent=self._account_sheet_window or self,
                        )
                    else:
                        messagebox.showinfo(
                            "Таблица аккаунтов",
                            f"Готово. {summary}.",
                            parent=self._account_sheet_window or self,
                        )
            self.after(0, finished)

        future = bg_worker.submit(task())
        self._track_background_future("account_sheet_sync", future)

    def open_account_spreadsheet_dialog(self):
        if self._account_sheet_window is not None:
            try:
                if self._account_sheet_window.winfo_exists():
                    self._account_sheet_window.deiconify()
                    self._account_sheet_window.lift()
                    self._account_sheet_window.focus_force()
                    return
            except tk.TclError:
                pass

        win = self._create_toplevel()
        self._account_sheet_window = win
        win.title("Excel / Google Sheets — аккаунты")
        self._size_dialog(
            win,
            width_ratio=0.72,
            height_ratio=0.80,
            max_width=1080,
            max_height=900,
            min_width=820,
            min_height=680,
        )

        root = ttk.Frame(win, padding=14)
        root.pack(fill="both", expand=True)
        ttk.Label(
            root,
            text="📊 Таблица аккаунтов",
            style="Section.TLabel",
        ).pack(anchor="w")
        ttk.Label(
            root,
            text=(
                "Программа ведёт отдельную историю: аккаунт остаётся строкой даже после удаления из приложения. "
                "Синхронизация односторонняя — таблица не может случайно изменить Session или настройки аккаунта."
            ),
            wraplength=920,
        ).pack(anchor="w", pady=(4, 10))

        general = ttk.LabelFrame(root, text="Общие настройки", padding=10)
        general.pack(fill="x", pady=(0, 10))
        general.columnconfigure(1, weight=1)
        auto_var = tk.BooleanVar(value=bool(self.config_data.get("account_sheet_sync_enabled", True)))
        include_passwords_var = tk.BooleanVar(value=bool(self.config_data.get("account_sheet_include_passwords", False)))
        interval_var = tk.StringVar(value=str(self.config_data.get("account_sheet_sync_interval_minutes", 5)))
        ttk.Checkbutton(
            general,
            text="Автосинхронизация",
            variable=auto_var,
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=2)
        ttk.Label(general, text="Обновлять каждые, минут:").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(general, textvariable=interval_var, width=10).grid(row=1, column=1, sticky="w", pady=2)
        ttk.Checkbutton(
            general,
            text="Выгружать пароль 2FA",
            variable=include_passwords_var,
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 2))
        ttk.Label(
            general,
            text="Если включить — пароль 2FA будет храниться в Excel/Google Sheets открытым текстом.",
            style="Muted.TLabel",
            wraplength=850,
        ).grid(row=3, column=0, columnspan=3, sticky="w")

        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True)

        excel_tab = ttk.Frame(notebook, padding=12)
        google_tab = ttk.Frame(notebook, padding=12)
        notebook.add(excel_tab, text="Excel")
        notebook.add(google_tab, text="Google Sheets")

        excel_tab.columnconfigure(1, weight=1)
        excel_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("account_sheet_excel_enabled", False)))
        excel_path_var = tk.StringVar(value=str(self.config_data.get("account_sheet_excel_path", "") or ""))
        excel_sheet_var = tk.StringVar(value=str(self.config_data.get("account_sheet_excel_sheet_name", "Аккаунты") or "Аккаунты"))
        ttk.Checkbutton(excel_tab, text="Синхронизировать с Excel", variable=excel_enabled_var).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        ttk.Label(excel_tab, text="Файл .xlsx:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(excel_tab, textvariable=excel_path_var).grid(row=1, column=1, sticky="ew", pady=4)

        def browse_excel():
            current = excel_path_var.get().strip()
            chosen = filedialog.asksaveasfilename(
                parent=win,
                title="Выберите или создайте Excel-файл",
                defaultextension=".xlsx",
                filetypes=[("Excel", "*.xlsx")],
                initialfile=Path(current).name if current else "telegram_accounts.xlsx",
                initialdir=str(Path(current).parent) if current else str(BASE_DIR),
            )
            if chosen:
                excel_path_var.set(chosen)
                excel_enabled_var.set(True)

        ttk.Button(excel_tab, text="Выбрать…", command=browse_excel).grid(row=1, column=2, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(excel_tab, text="Лист:").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(excel_tab, textvariable=excel_sheet_var, width=24).grid(row=2, column=1, sticky="w", pady=4)
        ttk.Label(
            excel_tab,
            text=(
                "Файл можно держать где угодно: на рабочем столе, диске или в папке облачного диска. "
                "Столбец «Комментарий» программа сохраняет и не затирает при обновлении."
            ),
            wraplength=780,
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(10, 0))

        google_tab.columnconfigure(1, weight=1)
        google_enabled_var = tk.BooleanVar(value=bool(self.config_data.get("account_sheet_google_enabled", False)))
        google_credentials_var = tk.StringVar(value=str(self.config_data.get("account_sheet_google_credentials_path", "") or ""))
        google_url_var = tk.StringVar(value=str(self.config_data.get("account_sheet_google_url", "") or ""))
        google_worksheet_var = tk.StringVar(value=str(self.config_data.get("account_sheet_google_worksheet", "Аккаунты") or "Аккаунты"))
        google_email_var = tk.StringVar(value="")

        ttk.Checkbutton(google_tab, text="Синхронизировать с Google Sheets", variable=google_enabled_var).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        ttk.Label(google_tab, text="Service account JSON:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(google_tab, textvariable=google_credentials_var).grid(row=1, column=1, sticky="ew", pady=4)

        def refresh_google_email():
            email = self.account_sheet_sync.google_service_account_email(google_credentials_var.get())
            google_email_var.set(email or "email не найден")

        def browse_google_credentials():
            chosen = filedialog.askopenfilename(
                parent=win,
                title="Service account JSON",
                filetypes=[("JSON", "*.json"), ("Все файлы", "*.*")],
            )
            if chosen:
                google_credentials_var.set(chosen)
                google_enabled_var.set(True)
                refresh_google_email()

        ttk.Button(google_tab, text="Выбрать…", command=browse_google_credentials).grid(row=1, column=2, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(google_tab, text="Ссылка / ID таблицы:").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(google_tab, textvariable=google_url_var).grid(row=2, column=1, columnspan=2, sticky="ew", pady=4)
        ttk.Label(google_tab, text="Лист:").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(google_tab, textvariable=google_worksheet_var, width=24).grid(row=3, column=1, sticky="w", pady=4)
        ttk.Label(google_tab, text="Email для доступа:").grid(row=4, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(google_tab, textvariable=google_email_var, state="readonly").grid(row=4, column=1, sticky="ew", pady=4)
        ttk.Button(google_tab, text="Обновить", command=refresh_google_email).grid(row=4, column=2, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(
            google_tab,
            text=(
                "Для Google Sheets нужен service account JSON. Откройте нужную Google-таблицу → «Поделиться» → "
                "добавьте показанный выше email как редактора. После этого вставьте ссылку на таблицу."
            ),
            wraplength=780,
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 0))
        refresh_google_email()

        status_var = tk.StringVar(value="История сохраняет текущие и ранее удалённые аккаунты.")
        ttk.Label(root, textvariable=status_var, style="Muted.TLabel", wraplength=900).pack(anchor="w", pady=(10, 6))

        buttons = ttk.Frame(root)
        buttons.pack(fill="x")

        def save_settings(sync_now=False):
            try:
                interval = int(interval_var.get().strip())
                if interval < 1 or interval > 1440:
                    raise ValueError("Интервал должен быть от 1 до 1440 минут.")
                if excel_enabled_var.get() and not excel_path_var.get().strip():
                    raise ValueError("Для Excel выберите файл .xlsx.")
                if google_enabled_var.get():
                    if not google_credentials_var.get().strip():
                        raise ValueError("Для Google Sheets выберите service account JSON.")
                    if not google_url_var.get().strip():
                        raise ValueError("Для Google Sheets вставьте ссылку или ID таблицы.")
            except ValueError as exc:
                return messagebox.showerror("Таблица аккаунтов", str(exc), parent=win)

            self.config_data["account_sheet_sync_enabled"] = bool(auto_var.get())
            self.config_data["account_sheet_sync_interval_minutes"] = interval
            self.config_data["account_sheet_include_passwords"] = bool(include_passwords_var.get())
            self.config_data["account_sheet_excel_enabled"] = bool(excel_enabled_var.get())
            self.config_data["account_sheet_excel_path"] = excel_path_var.get().strip()
            self.config_data["account_sheet_excel_sheet_name"] = excel_sheet_var.get().strip() or "Аккаунты"
            self.config_data["account_sheet_google_enabled"] = bool(google_enabled_var.get())
            self.config_data["account_sheet_google_credentials_path"] = google_credentials_var.get().strip()
            self.config_data["account_sheet_google_url"] = google_url_var.get().strip()
            self.config_data["account_sheet_google_worksheet"] = google_worksheet_var.get().strip() or "Аккаунты"
            self.persist_config(create_snapshot=False)
            self._capture_account_sheet_ledger()
            self._reschedule_account_sheet_sync(initial=False)
            status_var.set("Настройки сохранены.")
            if sync_now:
                self._run_account_sheet_sync(manual=True)

        def close_window():
            self._account_sheet_window = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        ttk.Button(buttons, text="Закрыть", command=close_window).pack(side="right")
        ttk.Button(buttons, text="Сохранить", command=lambda: save_settings(False)).pack(side="right", padx=(0, 8))
        ttk.Button(
            buttons,
            text="Сохранить и синхронизировать сейчас",
            style="Accent.TButton",
            command=lambda: save_settings(True),
        ).pack(side="right", padx=(0, 8))

        win.protocol("WM_DELETE_WINDOW", close_window)

    def _resume_background_after_export(self):
        if not self._export_pause_active:
            return
        resume_safe_mode = bool(self._export_resume_safe_mode)
        resume_standalone_ai = bool(self._export_resume_ai)
        self._export_pause_active = False
        self._export_resume_safe_mode = False
        self._export_resume_ai = False
        if self._closing:
            return

        self._update_autorun_ui()
        safe_started = False
        if resume_safe_mode:
            safe_started = self.start_safe_automation(
                silent=True,
                skip_initial_health_check=True
            )
        if resume_standalone_ai and (
            not safe_started or not self.config_data.get("safe_mode_auto_ai", True)
        ):
            self.auth.start_ai_responder(silent=True)
        if resume_safe_mode or resume_standalone_ai:
            self.log("▶ Фоновый режим автоматически восстановлен после экспорта.")

    async def _export_accounts(self, accounts, export_format, destination_root, include_passwords):
        if export_format in ("tdata", "both") and not OPENTELE_AVAILABLE:
            raise RuntimeError("Компонент TData недоступен")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_id = f"{stamp}_{uuid.uuid4().hex[:4]}"
        export_dir = Path(destination_root) / f"telegram_export_{batch_id}"
        await asyncio.to_thread(export_dir.mkdir, parents=True, exist_ok=False)
        password_lines = []
        sessions_exported = 0
        tdata_exported = 0
        skipped = 0
        errors = 0

        self.log(
            f"📦 Экспорт аккаунтов: {len(accounts)}; формат: {export_format}; "
            f"папка: {export_dir}"
        )
        for index, account in enumerate(accounts, start=1):
            phone = str(account.get("phone", "") or "без_номера")
            session_name = str(account.get("session", "") or "")
            try:
                source_session = self._session_artifact_paths(session_name)[0]
            except ValueError as exc:
                errors += 1
                self.log(f"⚠️ [{phone}] Экспорт пропущен: {exc}")
                continue
            if not source_session.is_file():
                skipped += 1
                self.log(f"⚠️ [{phone}] Нет файла {source_session.name}; экспорт пропущен.")
                continue

            country_name = str(account.get("country", "") or "🌐 Другое")
            country_dir = export_dir / country_session_folder(country_name)
            await asyncio.to_thread(country_dir.mkdir, parents=True, exist_ok=True)
            folder_name = safe_export_folder_name(
                f"{phone}_{session_name}_{account.get('id') or index}_{index}",
                fallback=f"account_{index}"
            )
            account_dir = country_dir / folder_name
            await asyncio.to_thread(account_dir.mkdir, parents=True, exist_ok=False)
            exported_anything = False
            exported_components = []

            if export_format in ("tdata", "both"):
                try:
                    self.log(f"   [{phone}] Конвертация в TData...")
                    async with self.auth.global_operation_slot():
                        async with self.auth.account_client(account) as client:
                            tdesktop = await TDesktop.FromTelethon(
                                client=client,
                                flag=UseCurrentSession
                            )
                            await asyncio.to_thread(
                                tdesktop.SaveTData,
                                str(account_dir / "tdata")
                            )
                    tdata_exported += 1
                    exported_anything = True
                    exported_components.append("tdata")
                except Exception as exc:
                    errors += 1
                    if isinstance(exc, ACCOUNT_STATUS_ERRORS):
                        self.auth.save_error_status(account, exc)
                    self.log(f"   ❌ [{phone}] Ошибка TData: {exc}")
                finally:
                    await self.auth.release_account_client(session_name)

            if export_format in ("session", "both"):
                try:
                    await self.auth.release_account_client(session_name)
                    source_json = self._write_session_json_for_account(account)
                    destination_session = account_dir / source_session.name
                    await asyncio.to_thread(shutil.copy2, source_session, destination_session)
                    await asyncio.to_thread(
                        shutil.copy2, source_json, account_dir / source_json.name
                    )
                    sessions_exported += 1
                    exported_anything = True
                    exported_components.append("session")
                except Exception as exc:
                    errors += 1
                    self.log(f"   ❌ [{phone}] Ошибка копирования session: {exc}")

            export_complete = record_account_export_result(
                account, export_format, batch_id, exported_components
            )
            self.save_account_entry(account, refresh=False)
            if not export_complete and exported_anything:
                self.log(
                    f"   ⚠️ [{phone}] Экспорт выполнен частично; "
                    "аккаунт не помечен как полностью экспортированный."
                )

            if include_passwords and exported_anything:
                password_lines.append(f"{phone}:{account.get('twoFA') or 'Неизвестен'}")

        if include_passwords:
            passwords_path = export_dir / "passwords.txt"
            passwords_path.write_text(
                "\n".join(password_lines) + ("\n" if password_lines else ""),
                encoding="utf-8"
            )
            try:
                os.chmod(passwords_path, 0o600)
            except OSError:
                pass

        self.audit_event(
            "accounts_exported",
            details={
                "requested": len(accounts),
                "format": export_format,
                "sessions": sessions_exported,
                "tdata": tdata_exported,
                "skipped": skipped,
                "errors": errors,
                "passwords_file": bool(include_passwords),
            }
        )
        self.log(
            f"✅ Экспорт завершён: session {sessions_exported}, TData {tdata_exported}, "
            f"пропущено {skipped}, ошибок {errors}."
        )
        if not self._closing:
            self.after(0, lambda: self.refresh_accounts(sync_disk=False))
        return {
            "path": export_dir,
            "sessions": sessions_exported,
            "tdata": tdata_exported,
            "skipped": skipped,
            "errors": errors,
        }

    async def _run_export_with_pause(self, accounts, export_format, destination_root, include_passwords):
        try:
            await self._stop_background_for_maintenance("экспортом")
            result = await self._export_accounts(
                accounts,
                export_format,
                destination_root,
                include_passwords
            )
            if not self._closing:
                result_path = str(result["path"])
                self.after(0, lambda: messagebox.showinfo(
                    "Экспорт завершён",
                    f"Папка: {result_path}\n\n"
                    f"Session: {result['sessions']}\n"
                    f"TData: {result['tdata']}\n"
                    f"Пропущено: {result['skipped']}\n"
                    f"Ошибок: {result['errors']}"
                ))
        except Exception as exc:
            self.log(f"❌ Экспорт не завершён: {exc}")
            if not self._closing:
                self.after(0, lambda error=str(exc): messagebox.showerror(
                    "Ошибка экспорта", error
                ))
        finally:
            if not self._closing:
                self.after(0, self._resume_background_after_export)

    def export_accounts_dialog(self, default_format="tdata"):
        all_accounts = list(self.config_data.get("accounts", []))
        if self._cleanup_pause_active:
            return self._open_prerequisite_window(
                title="Экспорт Session / TData",
                heading="Обслуживание ещё выполняется",
                message="Сначала завершите обслуживание базы.",
                disabled_action_text="Начать экспорт",
            )
        if self._export_pause_active:
            return self._open_prerequisite_window(
                title="Экспорт Session / TData",
                heading="Экспорт уже выполняется",
                message="Дождитесь завершения текущего экспорта.",
                disabled_action_text="Начать экспорт",
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return self._open_prerequisite_window(
                title="Экспорт Session / TData",
                heading="Задача ещё выполняется",
                message=f"Сначала завершите: {blocking_task}.",
                disabled_action_text="Начать экспорт",
            )

        selected_ids = {str(item_id) for item_id in self.accounts_tree.selection()}
        selected_accounts = [
            account for account in all_accounts
            if str(account.get("id")) in selected_ids
        ]

        known_countries = self.countries_for_accounts(all_accounts)

        win = self._create_toplevel()
        win.title("Экспорт Session / TData")
        self._size_dialog(win, width_ratio=0.56, height_ratio=0.80, max_width=920, max_height=900, min_width=780, min_height=720)
        self._set_adaptive_minsize(win, 600, 640)
        win.transient(self)
        win.focus_set()
        win.grab_set()

        scope_var = tk.StringVar(value="all")
        country_var = tk.StringVar(value="Все страны")
        count_var = tk.StringVar(value=str(len(all_accounts)))
        available_var = tk.StringVar(
            value=(
                f"Доступно: {len(all_accounts)}"
                if all_accounts else
                "Доступно: 0. Добавьте или импортируйте Session/TData, затем откройте экспорт снова."
            )
        )

        def current_scope_accounts():
            return all_accounts if scope_var.get() == "all" else selected_accounts

        def filtered_scope_accounts():
            country = country_var.get()
            return [
                account for account in current_scope_accounts()
                if country == "Все страны"
                or str(account.get("country", "") or "🌐 Другое") == country
            ]

        def update_available_count(*_):
            maximum = len(filtered_scope_accounts())
            available_var.set(
                f"Доступно для выбранного условия: {maximum}. "
                + (
                    f"Введите число от 1 до {maximum}."
                    if maximum else
                    (
                        "Добавьте или импортируйте Session/TData, затем откройте экспорт снова."
                        if not all_accounts else
                        "Измените страну или выбор в таблице."
                    )
                )
            )
            count_var.set(str(maximum))

        ttk.Label(win, text="Какие аккаунты экспортировать", style="Section.TLabel").pack(
            anchor="w", padx=18, pady=(16, 4)
        )
        ttk.Radiobutton(
            win,
            text=f"Все аккаунты ({len(all_accounts)})",
            variable=scope_var,
            value="all",
            command=update_available_count,
        ).pack(anchor="w", padx=22, pady=2)
        ttk.Radiobutton(
            win,
            text=f"Только выбранные в таблице ({len(selected_accounts)})",
            variable=scope_var,
            value="selected",
            command=update_available_count,
        ).pack(anchor="w", padx=22, pady=2)

        country_frame = ttk.Frame(win)
        country_frame.pack(fill="x", padx=18, pady=(12, 0))
        ttk.Label(country_frame, text="Страна", style="Section.TLabel").pack(side="left")
        country_box = ttk.Combobox(
            country_frame,
            textvariable=country_var,
            state="readonly",
            values=["Все страны"] + known_countries,
            width=28,
        )
        country_box.pack(side="right", fill="x", expand=True, padx=(12, 0))
        country_box.bind("<<ComboboxSelected>>", update_available_count)

        count_frame = ttk.Frame(win)
        count_frame.pack(fill="x", padx=18, pady=(10, 0))
        ttk.Label(count_frame, text="Сколько экспортировать", style="Section.TLabel").pack(side="left")
        ttk.Entry(count_frame, textvariable=count_var, width=12, justify="center").pack(side="right")
        ttk.Label(
            win, textvariable=available_var, wraplength=570
        ).pack(anchor="w", padx=22, pady=(3, 0))

        ttk.Label(win, text="Формат", style="Section.TLabel").pack(
            anchor="w", padx=18, pady=(14, 4)
        )
        if default_format not in {"session", "tdata", "both"}:
            default_format = "tdata"
        if default_format in {"tdata", "both"} and not OPENTELE_AVAILABLE:
            default_format = "session"
        format_var = tk.StringVar(value=default_format)
        ttk.Radiobutton(
            win, text="Только Session", variable=format_var, value="session"
        ).pack(anchor="w", padx=22, pady=2)
        tdata_button = ttk.Radiobutton(
            win, text="Только TData", variable=format_var, value="tdata"
        )
        tdata_button.pack(anchor="w", padx=22, pady=2)
        both_button = ttk.Radiobutton(
            win, text="Session + TData", variable=format_var, value="both"
        )
        both_button.pack(anchor="w", padx=22, pady=2)
        ttk.Label(
            win,
            text="TData — формат Telegram Desktop. Для каждого аккаунта будет создана отдельная папка tdata.",
            wraplength=520,
        ).pack(anchor="w", padx=22, pady=(4, 0))
        if not OPENTELE_AVAILABLE:
            tdata_button.state(["disabled"])
            both_button.state(["disabled"])
            ttk.Label(
                win,
                text="TData сейчас недоступна: компонент конвертации не установлен."
            ).pack(anchor="w", padx=22, pady=(2, 0))

        ttk.Label(win, text="Куда сохранить", style="Section.TLabel").pack(
            anchor="w", padx=18, pady=(14, 4)
        )
        folder_var = tk.StringVar(value=str(TDATA_EXPORT_DIR))
        folder_frame = ttk.Frame(win)
        folder_frame.pack(fill="x", padx=18, pady=2)
        ttk.Entry(folder_frame, textvariable=folder_var).pack(
            side="left", fill="x", expand=True
        )

        def choose_folder():
            initial_dir = folder_var.get().strip() or str(TDATA_EXPORT_DIR)
            selected_folder = filedialog.askdirectory(
                parent=win,
                title="Выберите папку для экспорта",
                initialdir=initial_dir
            )
            if selected_folder:
                folder_var.set(selected_folder)

        ttk.Button(folder_frame, text="Выбрать...", command=choose_folder).pack(
            side="left", padx=(6, 0)
        )

        include_passwords_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            win,
            text="Создать passwords.txt с известными паролями 2FA",
            variable=include_passwords_var
        ).pack(anchor="w", padx=18, pady=(14, 2))
        ttk.Label(
            win,
            text=(
                "По умолчанию файл паролей не создаётся. Session и TData дают доступ "
                "к аккаунту — храните экспорт в защищённом месте."
            ),
            wraplength=520
        ).pack(anchor="w", padx=18, pady=(0, 8))

        buttons = ttk.Frame(win)
        buttons.pack(fill="x", padx=18, pady=(10, 16))
        ttk.Button(buttons, text="Отмена", command=win.destroy).pack(side="right", padx=(6, 0))

        def start_export():
            if self._cleanup_pause_active or self._export_pause_active:
                return messagebox.showinfo(
                    "Операция выполняется",
                    "Сначала завершите текущее обслуживание или экспорт.",
                    parent=win
                )
            current_blocking_task = self._blocking_maintenance_task()
            if current_blocking_task:
                return messagebox.showinfo(
                    "Задача выполняется",
                    f"Сначала завершите: {current_blocking_task}.",
                    parent=win
                )

            source_accounts = current_scope_accounts()
            if not source_accounts:
                return messagebox.showwarning(
                    "Нет выбранных аккаунтов",
                    "Сначала выберите аккаунт в основной таблице.",
                    parent=win
                )
            try:
                accounts, available_count = select_accounts_for_export(
                    source_accounts, country_var.get(), count_var.get()
                )
            except ValueError as exc:
                return messagebox.showwarning("Количество аккаунтов", str(exc), parent=win)
            export_format = format_var.get()
            if export_format in ("tdata", "both") and not OPENTELE_AVAILABLE:
                return messagebox.showwarning(
                    "TData недоступна",
                    "Компонент конвертации TData не установлен.",
                    parent=win
                )
            destination_text = folder_var.get().strip()
            if not destination_text:
                return messagebox.showwarning(
                    "Не выбрана папка",
                    "Укажите папку для сохранения экспорта.",
                    parent=win
                )
            destination_root = Path(destination_text).expanduser()
            if destination_root.exists() and not destination_root.is_dir():
                return messagebox.showwarning(
                    "Некорректный путь",
                    "Выбранный путь не является папкой.",
                    parent=win
                )

            format_labels = {
                "session": "Только Session",
                "tdata": "Только TData",
                "both": "Session + TData",
            }
            password_note = "Да" if include_passwords_var.get() else "Нет"
            if not messagebox.askyesno(
                "Подтверждение экспорта",
                f"Аккаунтов: {len(accounts)}\n"
                f"Страна: {country_var.get()}\n"
                f"Доступно по условию: {available_count}\n"
                f"Формат: {format_labels[export_format]}\n"
                f"Файл паролей: {password_note}\n"
                f"Папка: {destination_root}\n\n"
                "Продолжить?",
                parent=win
            ):
                return

            safe_was_running = bool(self._safe_mode_running)
            ai_was_running = bool(self.auth._ai_responder_running)
            self._export_resume_safe_mode = safe_was_running
            self._export_resume_ai = ai_was_running and (
                not safe_was_running or not self._safe_mode_started_ai
            )
            self._export_pause_active = True
            self._update_autorun_ui()
            win.destroy()
            self.log("⏸ Экспорт временно приостанавливает фоновые функции...")
            started = self._submit_unique_background(
                "_export_running",
                "экспорт",
                self._run_export_with_pause(
                    list(accounts),
                    export_format,
                    destination_root,
                    bool(include_passwords_var.get())
                )
            )
            if not started:
                self._resume_background_after_export()

        start_export_button = ttk.Button(
            buttons,
            text="Начать экспорт",
            style="Accent.TButton",
            command=start_export
        )
        start_export_button.pack(side="right")
        if not all_accounts:
            start_export_button.state(["disabled"])

    async def _trash_exported_accounts(self, account_ids, country):
        try:
            await self._stop_background_for_maintenance("удалением экспортированных аккаунтов")
            wanted_ids = {str(account_id) for account_id in account_ids}
            candidates = [
                account for account in exported_accounts_for_country(
                    self.config_data.get("accounts", []), country
                )
                if str(account.get("id", "")) in wanted_ids
            ]
            if not candidates:
                if not self._closing:
                    self.after(0, lambda: messagebox.showinfo(
                        "Экспортированные аккаунты",
                        "Подходящих аккаунтов больше нет. База не изменена."
                    ))
                return
            self.audit_event(
                "exported_accounts_cleanup_started",
                details={"country": country, "count": len(candidates)},
            )
            await self._quarantine_accounts_impl(candidates, include_requires_login=False)
        except Exception as exc:
            self.log(f"❌ Экспортированные аккаунты не перемещены в Корзину: {exc}")
            if not self._closing:
                self.after(0, lambda error=str(exc): messagebox.showerror(
                    "Удаление не завершено", error
                ))
        finally:
            if not self._closing:
                self.after(0, self._resume_background_after_cleanup)

    def open_exported_accounts_cleanup_dialog(self):
        if self._cleanup_pause_active:
            return self._open_prerequisite_window(
                title="Удаление экспортированных аккаунтов",
                heading="Обслуживание ещё выполняется",
                message="Дождитесь завершения текущей операции.",
                disabled_action_text="Переместить в Корзину",
            )
        if self._export_pause_active:
            return self._open_prerequisite_window(
                title="Удаление экспортированных аккаунтов",
                heading="Экспорт ещё выполняется",
                message="Дождитесь завершения экспорта.",
                disabled_action_text="Переместить в Корзину",
            )
        blocking_task = self._blocking_maintenance_task()
        if blocking_task:
            return self._open_prerequisite_window(
                title="Удаление экспортированных аккаунтов",
                heading="Задача ещё выполняется",
                message=f"Сначала завершите: {blocking_task}.",
                disabled_action_text="Переместить в Корзину",
            )

        all_accounts = list(self.config_data.get("accounts", []))
        country_counts = {}
        for account in all_accounts:
            if not account.get("exported"):
                continue
            country = str(account.get("country", "") or "🌐 Другое")
            country_counts[country] = country_counts.get(country, 0) + 1

        ordered_countries = self.countries_for_accounts(
            [
                {"country": country}
                for country in country_counts
            ]
        )
        country_by_label = {
            f"{country} ({country_counts[country]})": country for country in ordered_countries
        }

        win = self._create_toplevel()
        win.title("Удаление экспортированных аккаунтов")
        self._size_dialog(win, width_ratio=0.66, height_ratio=0.68, max_width=1080, max_height=760, min_width=860, min_height=600)
        self._set_adaptive_minsize(win, 700, 470)
        win.transient(self)
        win.focus_set()
        win.grab_set()

        root = ttk.Frame(win, padding=16)
        root.pack(fill="both", expand=True)
        ttk.Label(
            root, text="Экспортированные аккаунты", style="Title.TLabel"
        ).pack(anchor="w")
        ttk.Label(
            root,
            text=(
                "Выберите страну. Аккаунты исчезнут из основной таблицы, а их Session "
                "будут перемещены в Корзину. Созданный экспорт останется на месте."
                if country_counts else
                "Пока нет аккаунтов с подтверждённым успешным экспортом. Здесь появится "
                "предпросмотр по странам после первого завершённого экспорта."
            ),
            wraplength=750,
        ).pack(anchor="w", pady=(3, 12))

        country_row = ttk.Frame(root)
        country_row.pack(fill="x", pady=(0, 8))
        ttk.Label(country_row, text="Страна", style="Section.TLabel").pack(side="left")
        country_label_var = tk.StringVar(value=next(iter(country_by_label), ""))
        country_box = ttk.Combobox(
            country_row,
            textvariable=country_label_var,
            state="readonly" if country_by_label else "disabled",
            values=list(country_by_label),
            width=34,
        )
        country_box.pack(side="right", fill="x", expand=True, padx=(12, 0))

        table_frame = ttk.Frame(root)
        table_frame.pack(fill="both", expand=True)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        preview = ttk.Treeview(
            table_frame,
            columns=("phone", "format", "exported_at", "session"),
            show="headings",
            selectmode="none",
        )
        for column, title, width, stretch in (
            ("phone", "Телефон", 145, False),
            ("format", "Формат", 90, False),
            ("exported_at", "Экспортирован", 145, False),
            ("session", "Session", 330, True),
        ):
            preview.heading(column, text=title)
            preview.column(column, width=width, minwidth=80, stretch=stretch)
        preview_y = ttk.Scrollbar(table_frame, orient="vertical", command=preview.yview)
        preview_x = ttk.Scrollbar(table_frame, orient="horizontal", command=preview.xview)
        preview.configure(yscrollcommand=preview_y.set, xscrollcommand=preview_x.set)
        preview.grid(row=0, column=0, sticky="nsew")
        preview_y.grid(row=0, column=1, sticky="ns")
        preview_x.grid(row=1, column=0, sticky="ew")
        self._register_mousewheel_target(preview)

        count_var = tk.StringVar()
        ttk.Label(root, textvariable=count_var, style="Section.TLabel").pack(
            anchor="w", pady=(8, 0)
        )

        def current_candidates():
            country = country_by_label.get(country_label_var.get(), "")
            return exported_accounts_for_country(all_accounts, country)

        def refresh_preview(*_):
            candidates = current_candidates()
            preview.delete(*preview.get_children())
            format_labels = {"session": "Session", "tdata": "TData", "both": "Оба"}
            for index, account in enumerate(candidates):
                preview.insert("", "end", iid=f"exported_{index}", values=(
                    account.get("phone") or "номер не определён",
                    format_labels.get(account.get("exported_format"), "Готов"),
                    account.get("exported_at") or "—",
                    account.get("session") or "—",
                ))
            if candidates:
                count_var.set(f"Будет перемещено в Корзину: {len(candidates)}")
            else:
                preview.insert("", "end", iid="empty_export_cleanup", values=(
                    "—", "Нет готовых экспортов", "—", "Сначала завершите экспорт аккаунтов"
                ))
                count_var.set("Будет перемещено в Корзину: 0")

        country_box.bind("<<ComboboxSelected>>", refresh_preview)
        refresh_preview()

        buttons = ttk.Frame(root)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="Отмена", command=win.destroy).pack(side="right", padx=(6, 0))

        def move_to_trash():
            candidates = current_candidates()
            country = country_by_label.get(country_label_var.get(), "")
            if not candidates:
                return messagebox.showinfo(
                    "Готово", "Для выбранной страны аккаунтов нет.", parent=win
                )
            if not messagebox.askyesno(
                "Переместить экспортированные аккаунты в Корзину?",
                f"Страна: {country}\n"
                f"Аккаунтов: {len(candidates)}\n\n"
                "Session будут удалены из рабочей базы, но их можно восстановить через Корзину. "
                "Экспортированные копии не удаляются.",
                icon="warning",
                parent=win,
            ):
                return

            safe_was_running = bool(self._safe_mode_running)
            ai_was_running = bool(self.auth._ai_responder_running)
            self._cleanup_resume_safe_mode = safe_was_running
            self._cleanup_resume_ai = ai_was_running and (
                not safe_was_running or not self._safe_mode_started_ai
            )
            self._cleanup_pause_active = True
            self._update_autorun_ui()
            win.destroy()
            self.log(
                f"🗑 Экспортированные аккаунты {country}: подготовка перемещения в Корзину..."
            )
            started = self._submit_unique_background(
                "_cleanup_sessions_running",
                "удаление экспортированных аккаунтов",
                self._trash_exported_accounts(
                    [str(account.get("id", "")) for account in candidates], country
                ),
            )
            if not started:
                self._resume_background_after_cleanup()

        move_button = ttk.Button(
            buttons,
            text="Переместить в Корзину",
            style="Accent.TButton",
            command=move_to_trash,
        )
        move_button.pack(side="right")
        if not country_by_label:
            move_button.state(["disabled"])

    def _submit_unique_background(self, flag_name, label, coroutine):
        if self._closing:
            coroutine.close()
            return False
        if getattr(self, flag_name, False):
            coroutine.close()
            messagebox.showinfo("Информация", f"Задача «{label}» уже выполняется.")
            return False
        setattr(self, flag_name, True)

        async def wrapped():
            try:
                await coroutine
            except Exception as exc:
                self.log(f"❌ Задача «{label}» аварийно завершена: {exc}")
            finally:
                setattr(self, flag_name, False)

        future = bg_worker.submit(wrapped())
        self._track_background_future(flag_name, future)
        return True

    def _track_background_future(self, key, future):
        key = str(key)
        with self._state_lock:
            self._background_futures[key] = future

        def forget(completed):
            with self._state_lock:
                if self._background_futures.get(key) is completed:
                    self._background_futures.pop(key, None)

        future.add_done_callback(forget)
        return future

    def _flush_ui_log_buffer(self):
        self._ui_log_flush_after_id = None
        if self._closing or not hasattr(self, "log_text"):
            return

        with self._state_lock:
            pending = list(self._ui_log_buffer)
            self._ui_log_buffer.clear()

        if not pending:
            return

        try:
            self.log_text.configure(state="normal")
            self.log_text.insert(
                "end",
                "".join(
                    f"[{stamp}] {text}\n"
                    for stamp, text in pending
                ),
            )

            lines = int(
                self.log_text.index("end-1c").split(".")[0]
            )
            if lines > self._ui_log_max_lines:
                remove_count = lines - self._ui_log_max_lines
                self.log_text.delete(
                    "1.0",
                    f"{max(1, remove_count)}.0",
                )

            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except tk.TclError:
            return

        with self._state_lock:
            has_more = bool(self._ui_log_buffer)

        if has_more and not self._closing:
            self._ui_log_flush_after_id = self.after(
                40,
                self._flush_ui_log_buffer,
            )

    def log(self, text):
        if self._closing:
            return
        stamp = time.strftime("%H:%M:%S")
        with self._state_lock:
            self._ui_log_buffer.append((stamp, str(text)))
            # A burst from hundreds of workers must not grow RAM without bound
            # if Tk is busy resizing a window or temporarily unresponsive.
            if len(self._ui_log_buffer) > 2000:
                del self._ui_log_buffer[:-1500]
            already_scheduled = self._ui_log_flush_after_id is not None
            if not already_scheduled:
                self._ui_log_flush_after_id = "pending"

        if already_scheduled:
            return
        try:
            callback_id = self.after(40, self._flush_ui_log_buffer)
            with self._state_lock:
                if self._ui_log_flush_after_id == "pending":
                    self._ui_log_flush_after_id = callback_id
        except (tk.TclError, RuntimeError):
            with self._state_lock:
                if self._ui_log_flush_after_id == "pending":
                    self._ui_log_flush_after_id = None

    def clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _tray_status_key(self):
        if (
            bool(self.config_data.get("connectivity_watch_enabled", True))
            and not bool(self._network_online)
        ):
            return "offline"
        if self._safe_mode_running and self._safe_mode_stop_requested:
            return "stopping"
        if (
            bool(self._maintenance_mode)
            or bool(self._cleanup_pause_active)
            or bool(self._export_pause_active)
        ):
            return "paused"
        if self._safe_mode_running:
            return "running"
        return "stopped"

    def _tray_status_text(self):
        status = self._tray_status_key()
        if status == "offline":
            return "🔴 Нет соединения"
        if status == "stopping":
            return "🟠 Автопилот останавливается"
        if status == "paused":
            if self._maintenance_mode:
                return "🟡 Режим обслуживания"
            return "🟡 Автопилот на паузе"
        if status == "running":
            mode_name = (
                "ТЕСТ"
                if self.config_data.get("test_mode", False)
                else "РАБОТА"
            )
            return f"🟢 Автопилот работает · {mode_name}"
        return "⚪ Автопилот выключен"

    def _tray_toggle_text(self):
        if self._safe_mode_running:
            return "⏹ Остановить автопилот"
        return "▶ Запустить автопилот"

    def _tray_maintenance_text(self):
        if self._maintenance_mode:
            return "🛠 Выключить режим обслуживания"
        return "🛠 Включить режим обслуживания"

    def _build_tray_image(self, status=None):
        status = status or self._tray_status_key()
        app_icon = BASE_DIR / "app.ico"

        if app_icon.exists():
            try:
                with Image.open(app_icon) as source:
                    image = source.convert("RGBA").resize(
                        (64, 64),
                        Image.Resampling.LANCZOS,
                    )
            except (OSError, ValueError):
                image = None
        else:
            image = None

        if image is None:
            image = Image.new(
                "RGBA",
                (64, 64),
                (12, 24, 48, 255),
            )
            draw = ImageDraw.Draw(image)
            draw.ellipse(
                (5, 5, 59, 59),
                fill=(30, 128, 255, 255),
            )
            draw.polygon(
                [
                    (35, 10),
                    (21, 35),
                    (31, 35),
                    (27, 54),
                    (45, 28),
                    (34, 28),
                ],
                fill=(255, 255, 255, 255),
            )

        # Small status dot in the bottom-right corner:
        # green = running, grey = stopped, yellow/orange = paused/stopping,
        # red = no system connection.
        dot_colors = {
            "running": (46, 204, 113, 255),
            "stopped": (142, 154, 168, 255),
            "paused": (241, 196, 15, 255),
            "stopping": (243, 156, 18, 255),
            "offline": (231, 76, 60, 255),
        }
        draw = ImageDraw.Draw(image)
        # Make the tray status indicator much more visible on the Windows tray:
        # larger dark backing circle + larger coloured status dot.
        draw.ellipse(
            (35, 35, 63, 63),
            fill=(8, 14, 24, 245),
            outline=(255, 255, 255, 80),
            width=1,
        )
        draw.ellipse(
            (39, 39, 61, 61),
            fill=dot_colors.get(
                status,
                dot_colors["stopped"],
            ),
            outline=(255, 255, 255, 255),
            width=3,
        )
        return image

    def _tray_dispatch(self, callback):
        try:
            self.after(0, callback)
        except tk.TclError:
            pass

    def _tray_toggle_autopilot(self):
        if self._closing:
            return
        if self._safe_mode_running:
            self.stop_safe_automation(silent=True)
        else:
            self.start_safe_automation(silent=True)
        self._refresh_tray_state()

    def _tray_open_and_call(self, callback):
        if self._closing:
            return
        self._restore_from_tray()
        try:
            self.after(80, callback)
        except tk.TclError:
            pass

    def _refresh_tray_state(self):
        icon = getattr(self, "_tray_icon", None)
        if icon is None:
            return
        try:
            icon.icon = self._build_tray_image()
            icon.title = (
                "Telegram Account Manager — "
                + self._tray_status_text().replace("🟢 ", "")
                .replace("⚪ ", "")
                .replace("🟡 ", "")
                .replace("🟠 ", "")
                .replace("🔴 ", "")
            )
            try:
                icon.update_menu()
            except Exception:
                pass
        except Exception:
            pass

    def _ensure_tray_icon(self):
        if pystray is None:
            self.log(
                "⚠️ Системный трей недоступен: "
                "компонент pystray не установлен."
            )
            return False
        if self._tray_icon is not None:
            self._refresh_tray_state()
            return True

        def request_restore(_icon=None, _item=None):
            self._tray_dispatch(self._restore_from_tray)

        def request_toggle_autopilot(_icon=None, _item=None):
            self._tray_dispatch(self._tray_toggle_autopilot)

        def request_monitor(_icon=None, _item=None):
            self._tray_dispatch(
                lambda: self._tray_open_and_call(
                    self.open_autopilot_dashboard
                )
            )

        def request_health(_icon=None, _item=None):
            self._tray_dispatch(
                lambda: self._tray_open_and_call(
                    self.open_health_analytics
                )
            )

        def request_settings(_icon=None, _item=None):
            self._tray_dispatch(
                lambda: self._tray_open_and_call(
                    self.open_settings_hub
                )
            )

        def request_maintenance(_icon=None, _item=None):
            self._tray_dispatch(self.toggle_maintenance_mode)

        def request_exit(_icon=None, _item=None):
            self._tray_dispatch(
                lambda: self.on_close(force_exit=True)
            )

        try:
            menu = pystray.Menu(
                pystray.MenuItem(
                    "Открыть",
                    request_restore,
                    default=True,
                ),
                pystray.MenuItem(
                    lambda *_args: self._tray_status_text(),
                    None,
                    enabled=False,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    lambda *_args: self._tray_toggle_text(),
                    request_toggle_autopilot,
                ),
                pystray.MenuItem(
                    "🖥 Монитор автопилота",
                    request_monitor,
                ),
                pystray.MenuItem(
                    lambda *_args: self._tray_maintenance_text(),
                    request_maintenance,
                ),
                pystray.MenuItem(
                    "🩺 Здоровье",
                    request_health,
                ),
                pystray.MenuItem(
                    "⚙ Настройки",
                    request_settings,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    "Выйти из программы",
                    request_exit,
                ),
            )
            icon = pystray.Icon(
                "telegram_account_manager",
                self._build_tray_image(),
                (
                    "Telegram Account Manager — "
                    + self._tray_status_text()
                ),
                menu,
            )
            self._tray_icon = icon

            def run_icon():
                try:
                    icon.run()
                except Exception as exc:
                    try:
                        with open(
                            LOG_FILE,
                            "a",
                            encoding="utf-8",
                        ) as log_file:
                            log_file.write(
                                f"[SYSTEM] Ошибка системного трея: {exc}\n"
                            )
                    except Exception:
                        pass
                finally:
                    if self._tray_icon is icon:
                        self._tray_icon = None

            self._tray_thread = threading.Thread(
                target=run_icon,
                name="telegram-manager-tray",
                daemon=True,
            )
            self._tray_thread.start()
            self._refresh_tray_state()
            return True
        except Exception as exc:
            self._tray_icon = None
            self.log(
                f"⚠️ Не удалось создать значок в трее: {exc}"
            )
            return False

    def _stop_tray_icon(self):
        icon = self._tray_icon
        self._tray_icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        self._tray_thread = None

    def _minimize_to_tray(self):
        if self._closing or not self._ensure_tray_icon():
            return False

        try:
            current_state = str(self.state())
        except tk.TclError:
            current_state = "normal"
        self._tray_restore_state = "zoomed" if current_state == "zoomed" else "normal"

        hidden = []
        try:
            for child in self.winfo_children():
                if isinstance(child, tk.Toplevel):
                    try:
                        if child.winfo_exists() and child.winfo_viewable():
                            hidden.append(child)
                            child.withdraw()
                    except tk.TclError:
                        pass
        except tk.TclError:
            pass
        self._tray_hidden_windows = hidden

        try:
            self.withdraw()
        except tk.TclError:
            return False

        self.log("▾ Программа свёрнута в системный трей и продолжает работать.")

        icon = self._tray_icon
        if icon is not None and not self._tray_notice_shown:
            self._tray_notice_shown = True

            def notify_later():
                try:
                    icon.notify(
                        "Программа продолжает работать в фоне. Двойной клик по значку — открыть.",
                        "Telegram Account Manager",
                    )
                except Exception:
                    pass

            threading.Thread(
                target=notify_later,
                name="telegram-manager-tray-notify",
                daemon=True,
            ).start()
        return True

    def _restore_from_tray(self):
        if self._closing:
            return
        try:
            self.deiconify()
            if self._tray_restore_state == "zoomed" and sys.platform == "win32":
                try:
                    self.state("zoomed")
                except tk.TclError:
                    pass
            else:
                self.state("normal")
                self._fit_window_to_current_monitor(self)
            self.lift()
            try:
                self.focus_force()
            except tk.TclError:
                pass
        except tk.TclError:
            return

        hidden = self._tray_hidden_windows
        self._tray_hidden_windows = []
        for child in hidden:
            try:
                if child.winfo_exists():
                    child.deiconify()
                    self._fit_window_to_current_monitor(child)
                    child.lift()
            except tk.TclError:
                pass

        self.log("▴ Окно программы восстановлено из системного трея.")

    def on_close(self, force_exit=False):
        if self._closing:
            return
        if (
            not force_exit
            and bool(self.config_data.get("ui_minimize_to_tray_on_close", True))
        ):
            if self._minimize_to_tray():
                return
        try:
            was_closing = self._closing
            self._closing = False
            self._save_ui_state()
            self._closing = was_closing
        except Exception:
            pass
        self._closing = True
        # Keep the tray icon until shutdown actually commits.  A long-running
        # file operation may abort closing; the user must still be able to
        # reopen the window from the tray in that case.
        self._safe_mode_stop_requested = True
        self._safe_mode_running = False
        self.auth._ai_responder_running = False
        self._close_account_filter_popup()
        if self._autopilot_dashboard_after_id is not None:
            try:
                self.after_cancel(self._autopilot_dashboard_after_id)
            except Exception:
                pass
            self._autopilot_dashboard_after_id = None
        if self._autopilot_startup_resume_after_id is not None:
            try:
                self.after_cancel(self._autopilot_startup_resume_after_id)
            except Exception:
                pass
            self._autopilot_startup_resume_after_id = None
        if self._health_check_after_id is not None:
            try:
                self.after_cancel(self._health_check_after_id)
            except Exception:
                pass
            self._health_check_after_id = None
        if self._backup_after_id is not None:
            try:
                self.after_cancel(self._backup_after_id)
            except Exception:
                pass
            self._backup_after_id = None
        if self._storage_retention_after_id is not None:
            try:
                self.after_cancel(self._storage_retention_after_id)
            except Exception:
                pass
            self._storage_retention_after_id = None
        for attr_name in (
            "_housekeeping_after_id",
            "_account_filter_after_id",
            "_account_render_after_id",
            "_ui_log_flush_after_id",
            "_account_sheet_sync_after_id",
            "_account_sheet_live_after_id",
            "_connectivity_after_id",
            "_problem_center_after_id",
            "_ui_state_after_id",
            "_state_snapshot_after_id",
            "_performance_after_id",
            "_global_search_after_id",
            "_unified_search_after_id",
            "_settings_hub_build_after_id",
        ):
            after_id = getattr(self, attr_name, None)
            if after_id is not None:
                try: self.after_cancel(after_id)
                except Exception: pass
                setattr(self, attr_name, None)

        async def _task():
            with self._state_lock:
                future_pairs = list(self._background_futures.items())
            future_pairs.extend([
                ("safe_mode", self._safe_mode_future),
                ("ai_responder", self.auth._ai_responder_future),
                ("manual_login", getattr(self.auth, "_manual_login_future", None)),
            ])
            unique = []
            seen = set()
            for key, future in future_pairs:
                if not future or future.done() or id(future) in seen:
                    continue
                seen.add(id(future))
                unique.append((str(key), future, asyncio.wrap_future(future)))
            if unique:
                await asyncio.wait([item[2] for item in unique], timeout=30)
                still_running = [item for item in unique if not item[1].done()]
                cancelable_prefixes = (
                    "safe_mode", "_safe_mode", "ai_responder", "manual_login",
                    "restart_ai", "release_", "_housekeeping",
                )
                for key, future, _wrapped in still_running:
                    if key.startswith(cancelable_prefixes):
                        future.cancel()
                critical = [
                    key for key, future, _wrapped in still_running
                    if not key.startswith(cancelable_prefixes) and not future.done()
                ]
                if critical:
                    def abort_close():
                        self._closing = False
                        self._reschedule_health_check(initial=False)
                        self._reschedule_backup(initial=False)
                        self._reschedule_storage_retention(initial=False)
                        self._reschedule_housekeeping(initial=False)
                        self._reschedule_account_sheet_sync(initial=False)
                        self._reschedule_connectivity_watch(initial=False)
                        self._reschedule_state_snapshot(initial=False)
                        # This may be a real Exit initiated while hidden.
                        # Never leave a live, inaccessible process behind.
                        try:
                            self.deiconify()
                            self.lift()
                        except tk.TclError:
                            pass
                        messagebox.showwarning(
                            "Завершение отложено",
                            "Операция с файлами или базой ещё выполняется. "
                            "Дождитесь её завершения и закройте программу повторно.\n\n"
                            f"Активно: {', '.join(sorted(set(critical)))}",
                            parent=self,
                        )
                    self.after(0, abort_close)
                    return
            try:
                await asyncio.wait_for(self.auth.release_all_clients(), timeout=10)
            except Exception as exc:
                try:
                    with open(LOG_FILE, "a", encoding="utf-8") as log_file:
                        log_file.write(f"[SYSTEM] Ошибка закрытия Telegram-клиентов: {exc}\n")
                except Exception:
                    pass
            def finish_close():
                try:
                    self.persist_config(create_snapshot=True)
                    if bool(self.config_data.get("state_snapshots_enabled", True)):
                        self._create_state_snapshot("shutdown", silent=True)
                    self.store.close()
                except Exception as exc:
                    try:
                        with open(LOG_FILE, "a", encoding="utf-8") as log_file:
                            log_file.write(f"[SYSTEM] Ошибка финального сохранения: {exc}\n")
                    except Exception:
                        pass
                self._stop_tray_icon()
                self._instance_guard.release()
                self.destroy()
            self.after(0, finish_close)

        bg_worker.submit(_task())

if __name__ == "__main__":
    try:
        app = App()
        app.mainloop()
    except SystemExit:
        raise
    except Exception as exc:
        import traceback
        startup_trace = traceback.format_exc()
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as log_file:
                log_file.write("[STARTUP ERROR] Ошибка после окна пароля:\n")
                log_file.write(startup_trace + "\n")
        except Exception:
            pass
        # pythonw.exe has no console. Make a startup failure visible instead of
        # silently leaving the user with no window after a valid password.
        try:
            error_root = tk.Tk()
            error_root.withdraw()
            try:
                app_icon = BASE_DIR / "app.ico"
                if app_icon.exists():
                    error_root.iconbitmap(default=str(app_icon))
            except Exception:
                pass
            messagebox.showerror(
                "Не удалось открыть Telegram Account Manager",
                "Пароль принят, но при создании основного интерфейса произошла ошибка.\n\n"
                f"{type(exc).__name__}: {exc}\n\n"
                "Подробности записаны в logs/app.log.",
                parent=error_root,
            )
            error_root.destroy()
        except Exception:
            pass
        raise
