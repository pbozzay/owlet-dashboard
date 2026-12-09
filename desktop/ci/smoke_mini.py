"""Drive the native single-window transition against a synthetic loopback site.

Only for an isolated runner: it takes port 8877 before launching the test app,
does not start the Python sidecar, and does not read any Owlet records.
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

PAGES = {
    "/": "full",
    "/desktop/mini": "mini",
}

# Report view size only after the native resize has settled. The harness then
# verifies the same window's WS_EX_TOPMOST on Windows before allowing the
# synthetic page to click the next link. No remote debugging endpoint needed.
PAGE = """<!doctype html><meta charset=utf-8><title>Owlet Dashboard</title>
{markup}
<script>
const phase = {stage};
const legacy = {legacy};
async function go() {{
  const baseline = Number(sessionStorage.getItem('baseline') || 0);
  const stage = phase === 'full' && baseline ? 'restored' : phase;
  const deadline = Date.now() + 12000;
  while (Date.now() < deadline) {{
    const ok = stage === 'full' ? innerWidth >= 700 :
      stage === 'mini' ? innerWidth <= 500 && innerWidth < baseline :
        Math.abs(innerWidth - baseline) <= 20;
    const control = document.querySelector(stage === 'mini' ? '#miniExpand' : '#desktopMiniEntry');
    const dataOk = !legacy || stage !== 'mini' ||
      (document.querySelector('#miniOxygen')?.textContent === '97%' &&
       document.querySelector('#miniAlert')?.textContent.includes('Fixture alert'));
    if (window.__OWLET_MINI_MODE__ && ok && control && dataOk) {{
      if (stage === 'full') sessionStorage.setItem('baseline', innerWidth);
      const response = await fetch('/checkpoint', {{
        method: 'POST', headers: {{'content-type':'application/json'}},
        body: JSON.stringify({{stage, width: innerWidth, height: innerHeight}})
      }});
      if (response.ok && stage !== 'restored') control.click();
      return;
    }}
    await new Promise(resolve => setTimeout(resolve, 100));
  }}
  await fetch('/checkpoint', {{
    method: 'POST', headers: {{'content-type':'application/json'}},
    body: JSON.stringify({{stage, width: innerWidth, error: 'window did not resize'}})
  }});
}}
window.addEventListener('load', go, {{once:true}});
</script>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        request = urlsplit(self.path)
        query = parse_qs(request.query)
        path = request.path
        legacy = self.server.legacy
        now = datetime.now(timezone.utc).isoformat()
        api = {
            "/api/accounts": {"accounts": [{"id": 42, "status": "active", "poll_interval_seconds": 5}]},
            "/api/devices": {"devices": [{"account_id": 42, "serial": "fixture-sock"}]},
            "/api/readings": [{"device_serial": "fixture-sock", "recorded_at": now,
                               "oxygen_saturation": 97, "heart_rate": 118, "battery": 52, "raw": {}}],
            "/api/notifications": {"items": [{"device_serial": "fixture-sock", "recorded_at": now,
                                            "severity": "warning", "title": "Fixture alert"}]},
        }
        if legacy and path in api:
            if path != "/api/accounts" and query.get("account") != ["42"]:
                self.send_error(400, "Account scope was lost")
                return
            if path in {"/api/readings", "/api/notifications"} and query.get("device") != ["fixture-sock"]:
                self.send_error(400, "Device scope was lost")
                return
            if path == "/api/readings" and (query.get("limit") != ["1"] or query.get("include_raw") != ["true"]):
                self.send_error(400, "Reading query must be bounded and carry provenance")
                return
            self.respond(200, "application/json", json.dumps(api[path]).encode())
            return
        if path not in PAGES:
            self.send_error(404)
            return
        stage = PAGES[path]
        if stage == "full":
            markup = '<header id="profileMenuWrap"></header>'
        elif legacy:
            markup = '<p>Not found</p>'
        else:
            markup = '<a id="miniExpand" href="/">Full dashboard</a>'
        data = PAGE.format(stage=json.dumps(stage), legacy=json.dumps(legacy), markup=markup).encode()
        self.respond(404 if legacy and stage == "mini" else 200, "text/html; charset=utf-8", data)

    def respond(self, status, kind, data):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != "/checkpoint":
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n <= 1024:
            self.send_error(400)
            return
        result = json.loads(self.rfile.read(n))
        ack = threading.Event()
        self.server.checkpoints.put((result, ack))
        self.send_response(204 if ack.wait(8) else 504)
        self.end_headers()


def windows_frame(pid: int) -> tuple[int, bool] | None:
    """Return the top-level window handle and current topmost style."""
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetWindowLongW.restype = wintypes.LONG
    u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and u32.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(hwnd, title, len(title))
            # The process can also have visible framework helper windows.
            # Match the dashboard's caption, then assert the same HWND
            # survives all three states and actually changes topmost style.
            if title.value == "Owlet Dashboard":
                found.append((hwnd, bool(u32.GetWindowLongW(hwnd, -20) & 0x8)))
        return True

    u32.EnumWindows.argtypes = [type(visit), wintypes.LPARAM]
    u32.EnumWindows(visit, 0)
    if len(found) > 1:
        raise AssertionError(f"Expected one visible Owlet Dashboard window, got {len(found)}")
    return found[0] if found else None


def run(binary: Path, *, legacy: bool):
    # Bind before launch: fail closed if another dashboard owns the real port.
    with ThreadingHTTPServer(("127.0.0.1", 8877), Handler) as server, tempfile.TemporaryDirectory(
        prefix="owlet-native-fixture-"
    ) as temp:
        server.legacy = legacy
        server.checkpoints = queue.Queue()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = dict(os.environ, LOCALAPPDATA=temp, HOME=temp, DATABASE_PATH=str(Path(temp) / "fixture.sqlite"))
        app = subprocess.Popen([str(binary)], env=env)
        hwnd = None
        try:
            for expected in ("full", "mini", "restored"):
                try:
                    result, ack = server.checkpoints.get(timeout=22)
                except queue.Empty as exc:
                    raise AssertionError(f"No {expected} checkpoint; app exit: {app.poll()}") from exc
                assert not result.get("error"), result
                assert result["stage"] == expected, result
                if sys.platform == "win32":
                    deadline = time.monotonic() + 6
                    pinned = expected == "mini"
                    while time.monotonic() < deadline:
                        frame = windows_frame(app.pid)
                        if frame is not None and frame[1] == pinned:
                            assert hwnd is None or hwnd == frame[0], "Mode change replaced the native window"
                            hwnd = frame[0]
                            break
                        time.sleep(0.12)
                    else:
                        raise AssertionError(f"Unexpected Windows topmost status in {expected}")
                print(f"{expected}: {result['width']} × {result['height']}", flush=True)
                ack.set()
            assert app.poll() is None, "App exited during the toggle"
        except Exception:
            candidates = [
                Path(temp) / "owlet-dashboard/desktop.log",
                Path(temp) / "Library/Application Support/Owlet Dashboard/desktop.log",
            ]
            for file in candidates:
                if file.exists():
                    print(file.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
            raise
        finally:
            app.terminate()
            try:
                app.wait(timeout=5)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()
            server.shutdown()
            thread.join(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--legacy", action="store_true")
    args = parser.parse_args()
    run(args.binary.resolve(), legacy=args.legacy)
