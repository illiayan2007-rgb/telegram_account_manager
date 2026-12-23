from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
MUTEX_NAME = "Local\\TelegramScenarioAppFixed"
SYNCHRONIZE = 0x00100000
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)


def app_running() -> bool:
    if os.name != "nt":
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, MUTEX_NAME)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


def choose_pythonw() -> Path:
    local = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
    if local.exists():
        return local
    return Path(sys.executable)


def main() -> int:
    deadline = time.monotonic() + 180
    # Give the parent a moment to begin graceful shutdown.
    time.sleep(0.8)
    while app_running() and time.monotonic() < deadline:
        time.sleep(0.5)

    launcher = BASE_DIR / "launcher.pyw"
    if not launcher.exists():
        return 2

    pythonw = choose_pythonw()
    kwargs = {
        "cwd": str(BASE_DIR),
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW | DETACHED_PROCESS
    subprocess.Popen([str(pythonw), str(launcher)], **kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
