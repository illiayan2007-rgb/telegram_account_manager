from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path
import tkinter as tk
from tkinter import messagebox

from integrations.runtime_state_snapshots import apply_pending_state_restore

from local_updater import (
    UPDATE_DIR_NAME,
    UpdateError,
    apply_update_package,
    apply_pending_last_rollback,
    current_version,
    ensure_update_dir,
    finalize_update,
    list_update_packages,
    mark_update_failed,
    recover_incomplete_update,
    rollback_update,
)

BASE_DIR = Path(__file__).resolve().parent
VENV_DIR = BASE_DIR / ".venv"
LOG_DIR = BASE_DIR / "logs"
STARTUP_LOG = LOG_DIR / "startup.log"
MAIN_FILE = BASE_DIR / "main.py"
REQ_FILE = BASE_DIR / "requirements.txt"
TDATA_REQ_FILE = BASE_DIR / "requirements-tdata.txt"
APP_ICON = BASE_DIR / "app.ico"
SPLASH_ART = BASE_DIR / "assets" / "splash_art.png"
LAUNCHER_STATE = VENV_DIR / ".tam_launcher_state.json"
INSTANCE_MUTEX = "Local\\TelegramScenarioAppFixed"

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _rotate_startup_log(max_bytes=10 * 1024 * 1024, backups=5) -> None:
    """Keep startup.log bounded across months of launcher runs."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if not STARTUP_LOG.exists() or STARTUP_LOG.stat().st_size < max(1, int(max_bytes)):
            return
        keep = max(1, int(backups))
        oldest = STARTUP_LOG.with_name(f"{STARTUP_LOG.name}.{keep}")
        if oldest.exists():
            oldest.unlink()
        for index in range(keep - 1, 0, -1):
            src = STARTUP_LOG.with_name(f"{STARTUP_LOG.name}.{index}")
            if src.exists():
                src.replace(STARTUP_LOG.with_name(f"{STARTUP_LOG.name}.{index + 1}"))
        STARTUP_LOG.replace(STARTUP_LOG.with_name(f"{STARTUP_LOG.name}.1"))
    except OSError:
        pass


_rotate_startup_log()

APP_USER_MODEL_ID = "TelegramAccountManager.Desktop"


def _set_windows_app_user_model_id() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


_set_windows_app_user_model_id()


def _set_windows_dpi_awareness() -> None:
    """Align Tk window coordinates with the selected monitor work area."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_set_windows_dpi_awareness()


def _host_python() -> Path:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.exists():
            return console
    return exe


def _venv_python(windowed: bool = False) -> Path:
    if os.name == "nt":
        name = "pythonw.exe" if windowed else "python.exe"
        return VENV_DIR / "Scripts" / name
    return VENV_DIR / "bin" / "python"


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with STARTUP_LOG.open("a", encoding="utf-8") as log:
        log.write("\n[launcher] " + " ".join(map(str, cmd)) + "\n")
        log.flush()
        return subprocess.run(
            cmd,
            cwd=BASE_DIR,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
            check=check,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )


def _imports_ok(python_exe: Path, imports: str) -> bool:
    if not python_exe.exists():
        return False
    try:
        result = _run([str(python_exe), "-c", imports], check=False)
        return result.returncode == 0
    except Exception:
        return False


def _requirements_digest() -> str:
    digest = hashlib.sha256()
    for path in (REQ_FILE, TDATA_REQ_FILE):
        digest.update(path.name.encode("utf-8"))
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _load_launcher_state() -> dict:
    try:
        return json.loads(LAUNCHER_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_launcher_state(payload: dict) -> None:
    LAUNCHER_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LAUNCHER_STATE.with_name(LAUNCHER_STATE.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, LAUNCHER_STATE)


def _app_is_running() -> bool:
    if os.name != "nt":
        return False
    SYNCHRONIZE = 0x00100000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, INSTANCE_MUTEX)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


class Launcher(tk.Tk):
    STAGE_TOTAL = 6
    BG = "#0b1424"
    PANEL = "#0e182a"
    CYAN = "#49d9ff"
    BLUE = "#258cff"
    WHITE = "#f5f8ff"
    MUTED = "#a8b5cd"

    @staticmethod
    def _monitor_workarea():
        """Use the pointer's monitor, excluding its taskbar, with a Tk fallback."""
        if os.name == "nt":
            try:
                class POINT(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

                class RECT(ctypes.Structure):
                    _fields_ = [
                        ("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long),
                    ]

                class MONITORINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", ctypes.c_ulong), ("rcMonitor", RECT),
                        ("rcWork", RECT), ("dwFlags", ctypes.c_ulong),
                    ]

                api = ctypes.windll.user32
                api.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
                api.GetCursorPos.restype = ctypes.c_bool
                api.MonitorFromPoint.argtypes = [POINT, ctypes.c_uint]
                api.MonitorFromPoint.restype = ctypes.c_void_p
                api.GetMonitorInfoW.argtypes = [
                    ctypes.c_void_p, ctypes.POINTER(MONITORINFO),
                ]
                api.GetMonitorInfoW.restype = ctypes.c_bool
                pointer = POINT()
                if api.GetCursorPos(ctypes.byref(pointer)):
                    monitor = api.MonitorFromPoint(pointer, 2)
                    if monitor:
                        info = MONITORINFO()
                        info.cbSize = ctypes.sizeof(MONITORINFO)
                        if api.GetMonitorInfoW(monitor, ctypes.byref(info)):
                            rect = info.rcWork
                            return (rect.left, rect.top, rect.right, rect.bottom)
            except Exception:
                pass
        return None

    def __init__(self) -> None:
        super().__init__()
        try:
            if APP_ICON.exists():
                self.iconbitmap(default=str(APP_ICON))
        except tk.TclError:
            pass
        self.title("Telegram Account Manager — запуск")
        self.configure(bg=self.BG)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._cancelled = False
        self._warning_messages: list[str] = []
        self._ui_events = queue.Queue()
        self._stage_index = 1
        self._stage_progress = 0.0
        self._update_in_progress = False
        self._splash_art = None

        workarea = self._monitor_workarea()
        if workarea is None:
            workarea = (0, 0, self.winfo_screenwidth(), self.winfo_screenheight())
        left, top, right, bottom = workarea
        usable_width = max(520, right - left)
        usable_height = max(330, bottom - top)
        width = max(520, min(910, usable_width - 28))
        height = max(330, min(390 if width < 870 else 475, usable_height - 28))
        x = left + max(0, (right - left - width) // 2)
        y = top + max(0, (bottom - top - height) // 2)
        self.geometry(f"{width}x{height}{x:+d}{y:+d}")
        compact = width < 870 or height < 415
        artwork_width = 210 if compact else 338
        title_size = 22 if compact else 31
        subtitle_size = 19 if compact else 26

        border = tk.Frame(
            self, bg=self.PANEL, highlightthickness=1,
            highlightbackground=self.BLUE, highlightcolor=self.BLUE,
        )
        border.pack(fill="both", expand=True, padx=3, pady=3)
        content = tk.Frame(border, bg=self.PANEL)
        content.pack(fill="both", expand=True, padx=22, pady=(24 if not compact else 10, 4))

        art_container = tk.Frame(
            content, width=artwork_width, height=artwork_width,
            bg=self.PANEL,
        )
        art_container.pack(side="left", anchor="center")
        art_container.pack_propagate(False)
        if SPLASH_ART.is_file():
            try:
                image = tk.PhotoImage(file=str(SPLASH_ART))
                if compact:
                    image = image.subsample(2, 2)
                self._splash_art = image
                tk.Label(
                    art_container, image=self._splash_art,
                    bg=self.PANEL, borderwidth=0,
                ).pack(expand=True)
            except tk.TclError:
                self._splash_art = None
        if self._splash_art is None:
            fallback = tk.Canvas(
                art_container, width=artwork_width, height=artwork_width,
                bg=self.PANEL, highlightthickness=0,
            )
            fallback.pack(expand=True)
            mid = artwork_width // 2
            radius = min(120, artwork_width // 2 - 15)
            fallback.create_oval(
                mid-radius, mid-radius, mid+radius, mid+radius,
                outline=self.BLUE, width=3,
            )
            fallback.create_polygon(
                mid - radius//2, mid + radius//5,
                mid + radius//2, mid - radius//3,
                mid + radius//6, mid + radius//2,
                mid - radius//10, mid + radius//7,
                fill=self.CYAN, outline=self.WHITE, width=2,
            )

        right_column = tk.Frame(content, bg=self.PANEL)
        right_column.pack(
            side="left", fill="both", expand=True,
            padx=(26 if not compact else 15, 0), pady=(12 if not compact else 0, 4),
        )
        tk.Frame(right_column, bg=self.CYAN, height=2).pack(fill="x", pady=(0, 20 if not compact else 9))
        tk.Label(
            right_column, text="TELEGRAM", bg=self.PANEL, fg=self.WHITE,
            font=("Segoe UI", title_size, "bold"), anchor="w",
        ).pack(fill="x")
        tk.Label(
            right_column, text="ACCOUNT MANAGER", bg=self.PANEL, fg=self.CYAN,
            font=("Segoe UI", subtitle_size, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, 21 if not compact else 7))
        tk.Label(
            right_column, text="ПРИЛОЖЕНИЕ ДЛЯ WINDOWS",
            bg=self.PANEL, fg="#d4e5ff", font=("Segoe UI", 10, "bold"),
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            right_column,
            text="Управление аккаунтами, сессиями и автопилотом",
            bg=self.PANEL, fg=self.MUTED, font=("Segoe UI", 11),
            justify="left", anchor="w", wraplength=max(200, width-artwork_width-115),
        ).pack(fill="x", pady=(9 if not compact else 4, 0))

        footer = tk.Frame(border, bg=self.PANEL)
        footer.pack(fill="x", side="bottom", padx=26, pady=(0, 19 if not compact else 10))
        meta = tk.Frame(footer, bg=self.PANEL)
        meta.pack(fill="x", pady=(0, 8))
        self.version_var = tk.StringVar(value=f"Версия {current_version(BASE_DIR)}")
        tk.Label(
            meta, textvariable=self.version_var, bg=self.PANEL,
            fg=self.MUTED, font=("Segoe UI", 10), anchor="w",
        ).pack(side="left")
        self.stage_var = tk.StringVar(value=f"Этап 1 из {self.STAGE_TOTAL}")
        tk.Label(
            meta, textvariable=self.stage_var, bg=self.PANEL,
            fg=self.CYAN, font=("Segoe UI", 10), anchor="e",
        ).pack(side="right")
        self.status_var = tk.StringVar(value="Проверяю запуск и окружение…")
        tk.Label(
            footer, textvariable=self.status_var, bg=self.PANEL,
            fg="#d3e3ff", font=("Segoe UI", 10),
            justify="left", anchor="w", wraplength=width-60,
        ).pack(fill="x", pady=(0, 10))
        self.progress = tk.Canvas(
            footer, height=9, bg="#1c3255", borderwidth=0,
            highlightthickness=0,
        )
        self.progress.pack(fill="x")
        self.progress.bind("<Configure>", lambda _event: self._render_progress())

        self.lift()
        self.attributes("-topmost", True)
        self.after(350, lambda: self.attributes("-topmost", False))
        self.after(80, self._drain_ui_events)
        self.after(100, lambda: threading.Thread(target=self._prepare, daemon=True).start())

    def _render_progress(self) -> None:
        """Progress is the number of completed stages, not a guessed download %."""
        try:
            width = max(1, self.progress.winfo_width())
            self.progress.delete("fill")
            amount = round(width * min(1.0, max(0.0, self._stage_progress)))
            if amount:
                self.progress.create_rectangle(
                    0, 0, amount, 9, fill=self.CYAN, outline="", tags="fill",
                )
        except tk.TclError:
            pass

    def _drain_ui_events(self) -> None:
        if self._cancelled:
            return
        try:
            while True:
                kind, value = self._ui_events.get_nowait()
                if kind == "status":
                    self.status_var.set(value)
                elif kind == "stage":
                    self._stage_index = value
                    self.stage_var.set(f"Этап {value} из {self.STAGE_TOTAL}")
                    self._stage_progress = (value - 1) / self.STAGE_TOTAL
                    self._render_progress()
                elif kind == "version":
                    self.version_var.set(f"Версия {value}")
                elif kind == "completed":
                    self.stage_var.set("Подготовка завершена")
                    self._stage_progress = 1.0
                    self._render_progress()
        except queue.Empty:
            pass
        try:
            self.after(80, self._drain_ui_events)
        except tk.TclError:
            pass

    def _set_status(self, text: str) -> None:
        self._ui_events.put(("status", str(text)))

    def _set_stage(self, stage: int, text: str) -> None:
        self._ui_events.put(("stage", max(1, min(self.STAGE_TOTAL, stage))))
        self._set_status(text)

    def _set_version(self, version: str) -> None:
        self._ui_events.put(("version", str(version)))

    def _on_close(self) -> None:
        if self._update_in_progress:
            messagebox.showinfo(
                "Обновление программы",
                "Дождитесь завершения установки обновления, прежде чем закрывать окно.",
                parent=self,
            )
            return
        self._cancelled = True
        self.destroy()

    def _ensure_dependencies(self, console_python: Path, *, force: bool = False) -> None:
        signature = _requirements_digest()
        state = _load_launcher_state()
        requirements_changed = state.get("requirements_sha256") != signature
        base_imports = "import telethon, socks, python_socks, PIL, phonenumbers, pyzipper, openpyxl, gspread, google.auth"

        if force or requirements_changed or not _imports_ok(console_python, base_imports):
            self._set_status("Устанавливаю/обновляю основные зависимости…")
            _run([str(console_python), "-m", "pip", "install", "-r", str(REQ_FILE)])

        if TDATA_REQ_FILE.exists() and (force or requirements_changed or not _imports_ok(console_python, "import opentele")):
            self._set_status("Проверяю необязательный компонент TData…")
            try:
                _run([str(console_python), "-m", "pip", "install", "-r", str(TDATA_REQ_FILE)])
            except Exception:
                with STARTUP_LOG.open("a", encoding="utf-8") as log:
                    log.write("[launcher] TData component install failed; continuing without it.\n")

        if not _imports_ok(console_python, base_imports):
            raise RuntimeError("Основные зависимости не установились корректно")
        _save_launcher_state({"requirements_sha256": signature})

    def _post_update_smoke(self, console_python: Path) -> None:
        py_files = [
            p for pattern in ("*.py", "*.pyw") for p in BASE_DIR.rglob(pattern)
            if ".venv" not in p.parts and UPDATE_DIR_NAME not in p.parts
        ]
        if py_files:
            _run([str(console_python), "-m", "py_compile", *map(str, py_files)])
        smoke = (
            "import local_updater, config, storage, core, main; "
            "import integrations.account_age, integrations.account_spreadsheet_sync, "
            "integrations.ai_cost_router, integrations.autopilot_scheduler, "
            "integrations.group_join_queue, integrations.managed_ai_dialogs, "
            "integrations.notification_history, integrations.runtime_metrics, "
            "integrations.runtime_state_snapshots, integrations.session_guard, "
            "integrations.telegram_contact_queue"
        )
        if not _imports_ok(console_python, smoke):
            raise RuntimeError("Новая версия не прошла проверку импорта")

    def _apply_local_updates(self, console_python: Path) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        ensure_update_dir(BASE_DIR)
        recovered = recover_incomplete_update(BASE_DIR, self._set_status)
        if recovered:
            self._warning_messages.append(
                "Предыдущее обновление было прервано. Программные файлы автоматически восстановлены."
            )

        packages = list_update_packages(BASE_DIR)
        if not packages:
            return
        if _app_is_running():
            self._warning_messages.append(
                "В папке обновлений есть ZIP, но Telegram Account Manager уже запущен. "
                "Обновление будет применено после полного закрытия программы."
            )
            return

        for package in packages:
            if self._cancelled:
                return
            session = None
            committed = False
            try:
                self._set_status(f"Найдено локальное обновление: {package.name}")
                session = apply_update_package(BASE_DIR, package, self._set_status)
                if session is None:
                    continue

                # requirements.txt itself may be part of the update package.
                self._ensure_dependencies(console_python, force=True)
                self._set_status(f"Проверяю обновление {session.version}…")
                self._post_update_smoke(console_python)
                finalize_update(BASE_DIR, session)
                self._set_version(session.version)
                committed = True
                self._set_status(f"Обновление {session.version} установлено успешно.")
                try:
                    with STARTUP_LOG.open("a", encoding="utf-8") as log:
                        log.write(f"[launcher] update {session.version}: SUCCESS\n")
                except Exception:
                    pass
            except Exception as exc:
                if session is not None and not committed:
                    try:
                        rollback_update(BASE_DIR, session)
                        # Restore dependency set for the rolled-back files.
                        self._ensure_dependencies(console_python, force=True)
                    except Exception as rollback_exc:
                        raise UpdateError(
                            f"Ошибка обновления: {exc}; дополнительно не удался откат: {rollback_exc}"
                        ) from rollback_exc
                mark_update_failed(package, str(exc))
                self._warning_messages.append(
                    f"Обновление «{package.name}» не установлено и было отключено. "
                    "Предыдущая версия сохранена. Подробности: logs\\startup.log"
                )
                try:
                    with STARTUP_LOG.open("a", encoding="utf-8") as log:
                        log.write(f"[launcher] update {package.name}: FAILED: {exc!r}\n")
                        log.write(traceback.format_exc() + "\n")
                except Exception:
                    pass

    def _prepare(self) -> None:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with STARTUP_LOG.open("a", encoding="utf-8") as log:
                log.write(f"\n=== launcher start; version {current_version(BASE_DIR)} ===\n")

            self._set_stage(1, "Проверяю, не запущена ли программа…")
            if _app_is_running():
                self.after(0, self._show_already_running)
                return

            self._set_stage(2, "Проверяю Python-окружение…")
            console_python = _venv_python(False)
            if not console_python.exists():
                self._set_status("Создаю локальное Python-окружение…")
                _run([str(_host_python()), "-m", "venv", str(VENV_DIR)])
                console_python = _venv_python(False)

            if self._cancelled:
                return

            self._set_stage(3, "Проверяю откат и восстановление состояния…")
            rollback_result = apply_pending_last_rollback(BASE_DIR)
            if rollback_result:
                self._set_version(current_version(BASE_DIR))
                self._warning_messages.append(
                    "Выполнен откат версии: "
                    f"{rollback_result.get('from_version')} → {rollback_result.get('to_version')}"
                )

            self._set_status("Проверяю восстановление состояния…")
            restored_state = apply_pending_state_restore(BASE_DIR)
            if restored_state:
                self._warning_messages.append(
                    "Состояние программы восстановлено из выбранного снимка: "
                    + ", ".join(restored_state)
                )

            self._set_stage(4, "Проверяю локальные обновления…")
            self._update_in_progress = True
            try:
                self._apply_local_updates(console_python)
            finally:
                self._update_in_progress = False

            if self._cancelled:
                return

            self._set_stage(5, "Проверяю компоненты приложения…")
            self._ensure_dependencies(console_python)

            if self._cancelled:
                return

            if self._warning_messages:
                self.after(0, self._show_warnings)
                return

            self._launch_app(console_python)
        except Exception as exc:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with STARTUP_LOG.open("a", encoding="utf-8") as log:
                log.write("[launcher] FATAL: " + repr(exc) + "\n")
                log.write(traceback.format_exc() + "\n")
            self.after(0, self._show_error, exc)

    def _launch_app(self, console_python: Path) -> None:
        self._set_stage(6, "Запускаю программу…")
        app_python = _venv_python(windowed=(os.name == "nt"))
        if not app_python.exists():
            app_python = console_python
        kwargs = {"cwd": str(BASE_DIR), "close_fds": True}
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        subprocess.Popen([str(app_python), str(MAIN_FILE)], **kwargs)
        self._ui_events.put(("completed", None))
        self.after(160, self.destroy)

    def _show_warnings(self) -> None:
        messagebox.showwarning(
            "Локальное обновление",
            "\n\n".join(self._warning_messages) + "\n\nБудет запущена текущая рабочая версия.",
            parent=self,
        )
        self._warning_messages.clear()
        self._launch_app(_venv_python(False))

    def _show_already_running(self) -> None:
        messagebox.showinfo(
            "Программа уже запущена",
            "Telegram Account Manager уже работает.\n\n"
            "Если вы положили ZIP в папку обновления, полностью закройте программу и снова откройте ярлык.",
            parent=self,
        )
        self.destroy()

    def _show_error(self, exc: Exception) -> None:
        messagebox.showerror(
            "Ошибка запуска",
            "Не удалось запустить Telegram Account Manager.\n\n"
            f"{exc}\n\nПодробности: logs\\startup.log",
            parent=self,
        )
        self.destroy()


if __name__ == "__main__":
    Launcher().mainloop()
