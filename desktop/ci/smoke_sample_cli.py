"""Smoke-test the packaged Windows GUI's direct sample launch on an isolated runner."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener


def close_window(pid: int) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    posted = 0
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def visit(hwnd, _):
        nonlocal posted
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            posted += bool(user32.PostMessageW(hwnd, 0x0010, 0, 0))  # WM_CLOSE
        return True

    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.EnumWindows(visit, 0)
    return posted


def listening(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def test_sample(executable: Path) -> None:
    if any(listening(port) for port in (8877, 8878)):
        raise RuntimeError("Run only on an isolated test machine")
    opener = build_opener(ProxyHandler({}))
    with tempfile.TemporaryDirectory() as temp:
        live = Path(temp) / "live.sqlite"
        proc = subprocess.Popen(
            [str(executable), "--test"],
            cwd=executable.parent,
            env={**os.environ, "DATABASE_PATH": str(live)},
        )
        try:
            deadline = time.monotonic() + 65
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("Desktop exited before sample mode started")
                try:
                    with opener.open("http://localhost:8878/api/mini", timeout=1) as result:
                        reading = json.load(result)["reading"]
                    if reading and reading["oxygen"] is not None:
                        break
                except OSError:
                    pass
                time.sleep(.2)
            else:
                raise RuntimeError("Sample readings never became available")
            assert not listening(8877), "Live collector started"
            assert not live.exists(), "Sample launch opened the live database"
            close_deadline = time.monotonic() + 15
            sent = 0
            while proc.poll() is None and time.monotonic() < close_deadline:
                sent += close_window(proc.pid)
                time.sleep(.2)
            if proc.poll() != 0:
                raise RuntimeError(f"Sample app did not close cleanly (posted {sent} close messages, exit={proc.poll()})")
            assert not listening(8878), "Sample collector survived exit"
            print("Desktop --test launched and stopped only the sample sidecar")
        finally:
            if proc.poll() is None:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], check=False)


if __name__ == "__main__":
    test_sample(Path(sys.argv[1]).resolve())
