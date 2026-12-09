"""Windows-only tray lifecycle and native toast dispatch; no Owlet data."""
from ctypes import WinDLL, wintypes
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

from smoke_mini import windows_frame

SESSION = "owlet_fixture=tray-session"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            data = b'<!doctype html><title>Owlet Dashboard</title><p>Tray runner fixture</p>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", SESSION + "; Path=/; HttpOnly; SameSite=Lax")
        elif SESSION not in self.headers.get("Cookie", ""):
            self.send_error(401, "Background worker did not carry the signed-in fixture cookie")
            return
        elif url.path == "/api/accounts":
            data = b'{"accounts":[{"id":42,"status":"active"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        elif url.path == "/api/notifications":
            if parse_qs(url.query).get("account") != ["42"]:
                self.send_error(400, "Background worker did not use the fixture account")
                return
            if self.server.notice is None:
                self.server.notice = datetime.now(timezone.utc)
            notice = self.server.notice
            items = [
                {"id": 42, "event_type": "low_oxygen", "severity": "critical",
                 "title": "Synthetic new alert", "message": "Runner only", "read_at": None,
                 "recorded_at": notice.isoformat()},
                {"id": 41, "event_type": "low_oxygen", "severity": "critical",
                 "title": "Synthetic older alert", "message": "Runner only", "read_at": None,
                 "recorded_at": (notice - timedelta(minutes=5)).isoformat()},
            ]
            self.server.polls += 1
            data = json.dumps({"items": items}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        else:
            self.send_error(404)
            return
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def until(accept, why, seconds=35):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        value = accept()
        if value:
            return value
        time.sleep(0.15)
    raise AssertionError(why)


def run(binary: Path, *, background: bool):
    with ThreadingHTTPServer(("127.0.0.1", 8877), Handler) as server, tempfile.TemporaryDirectory(
        prefix="owlet-tray-fixture-"
    ) as temp:
        server.polls = 0
        server.notice = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = Path(temp) / "owlet-dashboard/desktop-tray.json"
        log_path = config.with_name("desktop.log")
        if not background:
            config.parent.mkdir(parents=True)
            config.write_text('{"background":false,"informed":true}', encoding="utf-8")

        def log():
            return log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""

        u32 = WinDLL("user32", use_last_error=True)
        u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindow.argtypes = [wintypes.HWND]
        env = dict(os.environ, LOCALAPPDATA=temp, HOME=temp, DATABASE_PATH=str(Path(temp) / "unused.sqlite"))
        app = subprocess.Popen([str(binary)], env=env)
        try:
            frame = until(lambda: windows_frame(app.pid), "The Windows fixture window never appeared")
            hwnd = frame[0]
            until(lambda: "Windows dashboard tray installed" in log(), "The tray icon did not install")
            # Give WebView2 its fixture home response, including the test cookie.
            time.sleep(0.5)
            assert u32.PostMessageW(hwnd, 0x0010, 0, 0), "Could not post WM_CLOSE"
            if not background:
                assert app.wait(timeout=12) == 0, "Opting out must close the process"
                assert not server.polls, "Opting out started a background poll"
                print("Tray opt-out: close exited without starting background polling", flush=True)
                return

            until(lambda: u32.IsWindow(hwnd) and not u32.IsWindowVisible(hwnd),
                  "Closing did not hide and preserve the native window")
            def continued():
                assert app.poll() is None, "The default tray app exited after the window was hidden"
                return server.polls >= 2
            until(continued, "The hidden app did not continue authenticated alert polling")
            output = log()
            assert app.poll() is None and u32.IsWindow(hwnd), "App closed instead of staying in the tray"
            assert output.count("Windows toast delivered to the OS: tray notice") == 1, output
            assert output.count("Windows toast delivered to the OS: background dashboard alert") == 1, output
            assert json.loads(config.read_text(encoding="utf-8"))["informed"]
            print("Tray default: hidden window kept polling, first-close toast and one fresh alert reached Windows", flush=True)
        except Exception:
            print(log(), file=sys.stderr)
            raise
        finally:
            if app.poll() is None:
                app.terminate()
                try:
                    app.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    app.kill()
                    app.wait()
            server.shutdown()
            thread.join(timeout=5)


if __name__ == "__main__":
    binary = Path(sys.argv[1]).resolve()
    run(binary, background=True)
    run(binary, background=False)
