"""Windows-only tray lifecycle and native toast dispatch; no Owlet data."""
from ctypes import WinDLL, c_size_t, c_void_p, wintypes, byref
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from smoke_mini import windows_frame

SESSION = "owlet_fixture=tray-session"
MINI_PAGE = b"""<!doctype html><meta charset=utf-8><title>Owlet Dashboard</title>
<script>window.addEventListener("load", async () => {
  const stop = Date.now() + 10000;
  while (Date.now() < stop) {
    const btn = document.querySelector("#miniClose");
    if (btn && window.innerWidth <= 500) {
      const {x,y,width,height} = btn.getBoundingClientRect();
      await fetch("/mini-close-point", {method:"POST", body: JSON.stringify([x+width/2,y+height/2])});
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 100));
  }
});</script>"""



class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/mini-close-point":
            self.send_error(404)
            return
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 256:
            self.send_error(400)
            return
        self.server.close_point = json.loads(self.rfile.read(size))
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            data = b'<!doctype html><title>Owlet Dashboard</title><p>Tray runner fixture</p>'
            if self.server.use_button:
                data += b'<script>location.replace("/desktop/mini/player?desktop=1")</script>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", SESSION + "; Path=/; HttpOnly; SameSite=Lax")
        elif SESSION not in self.headers.get("Cookie", ""):
            self.send_error(401, "Background worker did not carry the signed-in fixture cookie")
            return
        elif url.path == "/desktop/mini/player" and self.server.use_button:
            data = MINI_PAGE
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        elif url.path == "/api/mini":
            data = b'{"poll_interval_seconds":5,"reading":null,"latest_notification":null}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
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
                {"id": 42, "event_type": "battery_threshold_10" if self.server.use_button else "low_oxygen",
                 "severity": "warning" if self.server.use_button else "critical",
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


def run(binary: Path, *, background: bool, use_button: bool = False):
    with ThreadingHTTPServer(("127.0.0.1", 8877), Handler) as server, tempfile.TemporaryDirectory(
        prefix="owlet-tray-fixture-"
    ) as temp:
        server.polls = 0
        server.notice = None
        server.use_button = use_button
        server.close_point = None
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
            if use_button:
                close_point = until(lambda: server.close_point, "Mini X was never visible")
                until(lambda: "background dashboard session captured" in log(), "No fixture session capture")
                u32.GetDpiForWindow.argtypes = [wintypes.HWND]
                u32.GetDpiForWindow.restype = wintypes.UINT
                u32.ClientToScreen.argtypes = [wintypes.HWND, c_void_p]
                u32.SetForegroundWindow.argtypes = [wintypes.HWND]
                u32.mouse_event.argtypes = [wintypes.DWORD] * 4 + [c_size_t]
                scale = (u32.GetDpiForWindow(hwnd) or 96) / 96
                point = wintypes.POINT(*(round(value * scale) for value in close_point))
                assert u32.ClientToScreen(hwnd, byref(point))
                u32.SetForegroundWindow(hwnd)
                assert u32.SetCursorPos(point.x, point.y), "Could not target the Mini X"
                u32.mouse_event(2, 0, 0, 0, 0)
                u32.mouse_event(4, 0, 0, 0, 0)
            else:
                # Give WebView2 its fixture home response, including the test cookie.
                time.sleep(0.5)
                assert u32.PostMessageW(hwnd, 0x0010, 0, 0), "Could not post WM_CLOSE"
            if not background:
                assert app.wait(timeout=12) == 0, "Opting out must close the process"
                assert not server.polls, "Opting out started a background poll"
                print(f"Tray opt-out ({'Mini X' if use_button else 'WM_CLOSE'}): exited without background polling", flush=True)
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
            print(f"Tray default ({'Mini X' if use_button else 'WM_CLOSE'}): hidden window kept polling, first-close toast and one fresh {'10% battery' if use_button else 'oxygen'} alert reached Windows", flush=True)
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


def run_owned(binary: Path):
    """Lifecycle regression with the actual packaged PyInstaller server."""
    def listening(port=8877):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            return False

    assert not listening() and not listening(8878), "Fixture must not take over a preexisting server"
    with tempfile.TemporaryDirectory(prefix="owlet-owned-server-fixture-") as temp:
        root = Path(temp) / "owlet-dashboard"
        root.mkdir()
        (root / "desktop-tray.json").write_text('{"background":false,"informed":true}', encoding="utf-8")
        env = dict(os.environ, LOCALAPPDATA=temp, HOME=temp,
                   DATABASE_PATH=str(Path(temp) / "fixture.sqlite"),
                   HOST="127.0.0.1", PORT="8877")
        app = subprocess.Popen([str(binary)], env=env)

        def bundled_processes():
            command = ("$p = @(Get-CimInstance Win32_Process -Filter "
                       "\"Name LIKE 'owlet-server%.exe'\" | "
                       "Select-Object ProcessId,ParentProcessId,ExecutablePath); "
                       "ConvertTo-Json -InputObject $p -Compress")
            data = subprocess.check_output(
                ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
                encoding="utf-8", timeout=10,
            )
            return [item for item in json.loads(data)
                    if item["ExecutablePath"] and Path(item["ExecutablePath"]).parent == binary.parent]

        try:
            frame = until(lambda: windows_frame(app.pid), "Owned-server desktop never appeared", seconds=60)
            assert listening(), "Packaged owned server did not start"
            processes = bundled_processes()
            roots = {p["ProcessId"] for p in processes if p["ParentProcessId"] == app.pid}
            assert roots and any(p["ParentProcessId"] in roots for p in processes), processes
            opener = build_opener(ProxyHandler({}))
            local = "http://127.0.0.1:8877"
            demo = "http://localhost:8878"
            assert b"Try with sample data" in opener.open(local + "/desktop", timeout=15).read()
            with opener.open(Request(local + "/desktop/sample", data=b"",
                                     headers={"Origin": local}), timeout=15) as response:
                assert response.url == demo + "/" and b"SAMPLE DATA" in response.read()
            # A 200 for the HTML alone can still produce an unstyled dashboard.
            expected_assets = Path(__file__).resolve().parents[2] / "app" / "static"
            for origin in (local, demo):
                for name, content_type in (
                    ("theme.css", "text/css"), ("insights.js", "application/javascript"),
                    ("mini.css", "text/css"), ("mini.js", "application/javascript"),
                ):
                    with opener.open(f"{origin}/{name}", timeout=5) as response:
                        assert response.headers.get_content_type() == content_type, response.url
                        assert response.read() == (expected_assets / name).read_bytes(), response.url
            with opener.open(demo + "/api/widget", timeout=5) as response:
                packet = json.load(response)
                assert packet["updated_at"] and packet["heart_rate"], packet
            print("Packaged live and sample dashboards served their CSS and JavaScript", flush=True)
            with opener.open(demo + "/api/accounts", timeout=5) as response:
                assert json.load(response)["accounts"][0]["display_name"] == "Sample sock"
            with opener.open(local + "/api/accounts", timeout=5) as response:
                assert json.load(response)["accounts"] == [], "Sample account leaked to live database"
            u32 = WinDLL("user32", use_last_error=True)
            u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            assert u32.PostMessageW(frame[0], 0x0010, 0, 0), "Could not close owned-server desktop"
            assert app.wait(timeout=20) == 0, "Desktop failed to exit"
            until(lambda: not listening() and not listening(8878),
                  "Owned collector or sample listener survived desktop exit", seconds=12)
            until(lambda: not bundled_processes(), "Owned PyInstaller processes still running", seconds=12)
            print("Owned PyInstaller bootloader and server exited; live and sample ports released", flush=True)
        except Exception:
            log = root / "desktop.log"
            if log.exists():
                print(log.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
            raise
        finally:
            if app.poll() is None:
                app.terminate()
                app.wait(timeout=5)


if __name__ == "__main__":
    WinDLL("user32").SetProcessDpiAwarenessContext(c_void_p(-4))
    binary = Path(sys.argv[1]).resolve()
    run(binary, background=True)
    run(binary, background=False)
    run(binary, background=True, use_button=True)
    run(binary, background=False, use_button=True)
    run_owned(binary)
