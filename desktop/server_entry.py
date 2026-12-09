"""Entry point for the frozen desktop sidecar (owlet-server.exe).

Runs the same FastAPI app as the hosted version, but preconfigured for a
single-user desktop install: local-only bind, platform app data, and the
admin/password convenience login enabled.
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path

DESKTOP_PORT = 8877  # outside Windows' common excluded port ranges


def _opt_out_of_power_throttling() -> None:
    """Windows 11 EcoQoS-throttles background processes: when our window loses
    focus, the 5s poll timers get coalesced into minutes-long gaps. Collection
    is the whole point of this process — explicitly opt out."""
    if sys.platform != "win32":
        return
    try:
        class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
            _fields_ = [
                ("Version", ctypes.c_ulong),
                ("ControlMask", ctypes.c_ulong),
                ("StateMask", ctypes.c_ulong),
            ]

        PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
        PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
        PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION = 0x4
        ProcessPowerThrottling = 4

        state = PROCESS_POWER_THROTTLING_STATE(
            PROCESS_POWER_THROTTLING_CURRENT_VERSION,
            PROCESS_POWER_THROTTLING_EXECUTION_SPEED
            | PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION,
            0,  # StateMask 0 with bits in ControlMask = throttling OFF for those bits
        )
        ctypes.windll.kernel32.SetProcessInformation(
            ctypes.windll.kernel32.GetCurrentProcess(),
            ProcessPowerThrottling,
            ctypes.byref(state),
            ctypes.sizeof(state),
        )
    except Exception:  # never let a throttling opt-out break startup
        pass


def main() -> None:
    _opt_out_of_power_throttling()
    if sys.platform == "darwin":
        data_dir = Path.home() / "Library" / "Application Support" / "Owlet Dashboard"
    else:
        data_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "owlet-dashboard"
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("DATABASE_PATH", str(data_dir / "owlet.sqlite3"))
    os.environ.setdefault("HOST", "127.0.0.1")
    os.environ.setdefault("PORT", str(DESKTOP_PORT))
    os.environ.setdefault("SEED_DEFAULT_ADMIN", "true")
    os.environ.setdefault("OWLET_DESKTOP", "1")

    import uvicorn

    from app.demo import DesktopSampleHost
    from app.main import create_app

    local_desktop = os.environ["HOST"] == "127.0.0.1" and os.environ["PORT"] == str(DESKTOP_PORT)
    server = uvicorn.Server(uvicorn.Config(
        create_app(desktop_sample=DesktopSampleHost() if local_desktop else None),
        host=os.environ["HOST"],
        port=int(os.environ["PORT"]),
        log_level="info",
    ))

    if os.environ.get("OWLET_DESKTOP_MANAGED") == "1" and sys.stdin is not None:
        # Private pipe created by the desktop shell. Standalone or reused
        # servers never opt into it, and no public shutdown route is needed.
        def watch_desktop():
            for line in sys.stdin:
                if line.strip() == "shutdown":
                    break
            server.should_exit = True

        threading.Thread(target=watch_desktop, daemon=True, name="desktop-lifetime").start()
    server.run()


if __name__ == "__main__":
    main()
