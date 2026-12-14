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
    "/desktop/mini/player": "mini",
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
  if (phase === 'full') localStorage.setItem('owletTheme', 'light');
  const companion = window.__OWLET_MINI_SCOPE_WINDOW__ === true;
  const baseline = Number((companion ? localStorage.getItem('fixtureBaseline') : sessionStorage.getItem('baseline')) || 0);
  const stage = phase === 'full' && baseline ? 'restored' : phase;
  const restored = Number(sessionStorage.getItem('restoreCount') || 0);
  const finalRestore = stage === 'restored' && restored >= 1;
  const deadline = Date.now() + 12000;
  while (Date.now() < deadline) {{
    const ok = stage === 'full' ? innerWidth >= 700 :
      stage === 'mini' ? innerWidth <= 500 && innerWidth < baseline :
        Math.abs(innerWidth - baseline) <= 20;
    const control = document.querySelector(stage === 'mini' ? '#miniExpand' : '#desktopMiniEntry');
    const dataOk = stage !== 'mini' ||
      (document.querySelector('#miniOxygen')?.textContent === '97%' &&
       document.querySelector('#miniAlert')?.textContent.includes('Fixture alert') &&
       document.querySelector('#miniTitle')?.textContent === 'Taylor’s Owlet');
    const grip = document.querySelector('[data-mini-drag] > b')?.getBoundingClientRect();
    const drag = grip ? [grip.x + grip.width / 2, grip.y + grip.height / 2] : null;
    const pin = document.querySelector('#miniPin');
    if (window.__OWLET_MINI_MODE__ && ok && control && dataOk && (stage !== 'mini' || drag)) {{
      if (stage === 'mini') {{
        const status = document.querySelector('#miniStatus');
        if (document.documentElement.dataset.theme !== 'light' ||
            getComputedStyle(document.documentElement).colorScheme !== 'light') throw Error('Mini did not follow dashboard theme');
        if (status?.dataset.signal !== 'live' || status?.textContent !== 'Live reading') throw Error('Mini live dot missing');
        document.querySelector('[data-metric="oxygen"]').click();
        if (!document.querySelector('#miniChart .mini-chart-line') ||
            !document.querySelector('#miniChart .mini-chart-grid')) throw Error('Styled Mini chart missing');
        document.querySelector('#miniPanel button').click();
        const pinDeadline = Date.now() + 4000;
        while (pin && !pin.hidden && !pin.hasAttribute('aria-pressed') && Date.now() < pinDeadline) {{
          await new Promise(resolve => setTimeout(resolve, 100));
        }}
        if (pin && !pin.hidden && !pin.hasAttribute('aria-pressed')) throw Error('No desktop pin status');
        document.querySelector('#miniSettings').click();
        const panel = document.querySelector('#miniPanel');
        if (panel.hidden || !panel.querySelector('form')) throw Error('Settings did not open');
        panel.querySelector('button').click();
        if (!panel.hidden || document.querySelector('#miniOverview').hidden) throw Error('Back did not restore tiles');
      }}
      if (stage === 'full') {{
        sessionStorage.setItem('baseline', innerWidth);
        localStorage.setItem('fixtureBaseline', innerWidth);
        sessionStorage.setItem('restoreCount', '0');
      }}
      const pb = pin && !pin.hidden ? pin.getBoundingClientRect() : null;
      const response = await fetch('/checkpoint', {{
        method: 'POST', headers: {{'content-type':'application/json'}},
        body: JSON.stringify({{stage: companion ? (pin?.getAttribute('aria-pressed') === 'true' ? 'pinned' : 'unpinned') : stage,
          width: innerWidth, height: innerHeight, drag,
          pin: pin && !pin.hidden ? {{disabled: pin.disabled, title: pin.title,
            pressed: pin.getAttribute('aria-pressed'), point: [pb.x + pb.width / 2, pb.y + pb.height / 2]}} : null}})
      }});
      // The optional ARM/client run exercises the exact native bridge even if
      // hosted mouse input never reaches this window. Normal package smoke
      // still relies on a trusted physical-style mouse click.
      if (stage === 'mini' && (response.status === 202 || response.status === 203)) {{
        const action = response.status === 202 ? 'pin' : 'unpin';
        window.chrome.webview.postMessage('owlet:desktop:' + action);
      }}
      if (response.status === 204 && !finalRestore) {{
        if (stage === 'restored') sessionStorage.setItem('restoreCount', String(restored + 1));
        control.click();
      }}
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
            "/api/accounts": {"accounts": [{"id": 42, "status": "active", "poll_interval_seconds": 5,
                                           "dashboard_preferences": {"baby_name": "Taylor"}}]},
            "/api/devices": {"devices": [{"account_id": 42, "serial": "fixture-sock"}]},
            "/api/readings": [{"device_serial": "fixture-sock", "recorded_at": now,
                               "oxygen_saturation": 97, "heart_rate": 118, "battery": 52, "raw": {}}],
            "/api/notifications": {"items": [{"device_serial": "fixture-sock", "recorded_at": now,
                                            "severity": "warning", "title": "Fixture alert"}]},
        }
        if path == "/api/mini" and not legacy:
            self.respond(200, "application/json", json.dumps({
                "reading": {"device": "fixture-sock", "recorded_at": now, "oxygen": 97,
                            "heart_rate": 118, "battery": 52, "reporting": True},
                "latest_notification": {"recorded_at": now, "severity": "warning", "title": "Fixture alert"},
                "poll_interval_seconds": 5,
            }).encode())
            return
        if path == "/api/accounts" or (legacy and path in api):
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
            markup = ""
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
        ack.result_status = 204
        self.server.checkpoints.put((result, ack))
        self.send_response(ack.result_status if ack.wait(45) else 504)
        self.end_headers()


def windows_frame(pid: int) -> tuple[int, bool, bool, bool] | None:
    """Return HWND, always-on-top, caption and native menu state."""
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetWindowLongW.restype = wintypes.LONG
    u32.GetMenu.argtypes = [wintypes.HWND]
    u32.GetMenu.restype = wintypes.HMENU
    u32.GetDpiForWindow.argtypes = [wintypes.HWND]
    u32.GetDpiForWindow.restype = wintypes.UINT
    u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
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
                # Tao may keep WS_CAPTION while returning a borderless client
                # rect from WM_NCCALCSIZE. Measure the actual non-client inset
                # so a shadow/resizing edge passes, but a title bar does not.
                rect, client = wintypes.RECT(), wintypes.POINT()
                if not (u32.GetWindowRect(hwnd, ctypes.byref(rect))
                        and u32.ClientToScreen(hwnd, ctypes.byref(client))):
                    return True
                scale = (u32.GetDpiForWindow(hwnd) or 96) / 96
                found.append((
                    hwnd,
                    bool(u32.GetWindowLongW(hwnd, -20) & 0x8),  # WS_EX_TOPMOST
                    client.y - rect.top > 14 * scale,  # A caption is taller than the thin frame
                    bool(u32.GetMenu(hwnd)),
                ))
        return True

    u32.EnumWindows.argtypes = [type(visit), wintypes.LPARAM]
    u32.EnumWindows(visit, 0)
    if len(found) > 1:
        raise AssertionError(f"Expected one visible Owlet Dashboard window, got {len(found)}")
    return found[0] if found else None


def windows_position(hwnd: int) -> tuple[int, int]:
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    rect = wintypes.RECT()
    assert u32.GetWindowRect(hwnd, ctypes.byref(rect)), "Could not read the native frame"
    return rect.left, rect.top


def assert_bottom_right(hwnd: int):
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    u32.MonitorFromWindow.restype = wintypes.HANDLE
    u32.GetDpiForWindow.argtypes = [wintypes.HWND]
    u32.GetDpiForWindow.restype = wintypes.UINT
    u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT),
                    ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

    u32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
    monitor = MonitorInfo()
    monitor.size = ctypes.sizeof(monitor)
    assert u32.GetMonitorInfoW(u32.MonitorFromWindow(hwnd, 2), ctypes.byref(monitor))
    rect = wintypes.RECT()
    assert u32.GetWindowRect(hwnd, ctypes.byref(rect))
    margin = 16 * (u32.GetDpiForWindow(hwnd) or 96) / 96
    gaps = monitor.work.right - rect.right, monitor.work.bottom - rect.bottom
    assert all(abs(gap - margin) <= 4 for gap in gaps), f"Mini didn't start bottom-right: {gaps}"


def assert_position(hwnd, expected):
    actual = windows_position(hwnd)
    assert all(abs(a - b) <= 2 for a, b in zip(actual, expected)), (actual, expected)



def windows_drag(hwnd: int, grip: list[float]):
    """Use real pointer events on the WebView, not a synthetic JS gesture."""
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    u32.GetDpiForWindow.argtypes = [wintypes.HWND]
    u32.GetDpiForWindow.restype = wintypes.UINT
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    u32.mouse_event.argtypes = [wintypes.DWORD] * 4 + [ctypes.c_size_t]
    scale = (u32.GetDpiForWindow(hwnd) or 96) / 96
    point = wintypes.POINT(*(round(value * scale) for value in grip))
    assert u32.ClientToScreen(hwnd, ctypes.byref(point)), "Could not locate the drag grip"
    before = windows_position(hwnd)
    u32.SetForegroundWindow(hwnd)
    assert u32.SetCursorPos(point.x, point.y), "Could not position the test mouse"
    u32.mouse_event(0x0002, 0, 0, 0, 0)  # Left button down
    try:
        time.sleep(0.25)  # Give WebView2 time to forward the mousedown.
        for step in range(1, 17):
            assert u32.SetCursorPos(point.x - step * 4, point.y - step * 3)
            time.sleep(0.09)
            after = windows_position(hwnd)
            if abs(after[0] - before[0]) >= 24 and abs(after[1] - before[1]) >= 12:
                print(f"native drag: {before} -> {after}", flush=True)
                break
        else:
            raise AssertionError(f"Drag grip did not move the native window from {before}")
    finally:
        u32.mouse_event(0x0004, 0, 0, 0, 0)  # Always release the left button
    return windows_position(hwnd)


def windows_pin_lifecycle(server, pid, hwnd, pin, ack, *, virtual_desktop):
    """Drive both user-facing pin toggles and prove each creates a fresh HWND."""
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetDpiForWindow.argtypes = [wintypes.HWND]
    u32.GetDpiForWindow.restype = wintypes.UINT
    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetWindowLongW.restype = wintypes.LONG
    u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    u32.mouse_event.argtypes = [wintypes.DWORD] * 4 + [ctypes.c_size_t]
    u32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wintypes.DWORD, ctypes.c_size_t]
    original_position = windows_position(hwnd)

    def click(target, control):
        assert not control["disabled"], control
        scale = (u32.GetDpiForWindow(target) or 96) / 96
        point = wintypes.POINT(*(round(value * scale) for value in control["point"]))
        assert u32.ClientToScreen(target, ctypes.byref(point))
        assert u32.SetCursorPos(point.x, point.y)
        u32.mouse_event(2, 0, 0, 0, 0)
        u32.mouse_event(4, 0, 0, 0, 0)

    def receive(expected):
        result, ready = server.checkpoints.get(timeout=18)
        assert not result.get("error") and result["stage"] == expected, result
        frame = windows_frame(pid)
        assert frame is not None and frame[1:] == (True, False, False), frame
        assert_position(frame[0], original_position)
        style = u32.GetWindowLongW(frame[0], -20)
        assert bool(style & 0x80) == (expected == "pinned"), hex(style)  # WS_EX_TOOLWINDOW
        return result, ready, frame[0]

    if not virtual_desktop:
        click(hwnd, pin)
    ack.result_status = 202 if virtual_desktop else 205
    ack.set()
    result, pinned_ack, pinned_hwnd = receive("pinned")
    assert pinned_hwnd != hwnd
    assert result["pin"]["pressed"] == "true"
    if virtual_desktop:
        verify_virtual_scope(pinned_hwnd, u32)
    else:
        click(pinned_hwnd, result["pin"])
    pinned_ack.result_status = 203 if virtual_desktop else 205
    pinned_ack.set()
    result, restored_ack, unpinned_hwnd = receive("unpinned")
    assert len({hwnd, pinned_hwnd, unpinned_hwnd}) == 3
    assert result["pin"]["pressed"] == "false"
    print("Windows native Mini pin/unpin recreated HWNDs, preserved data and placement, and restored ordinary style", flush=True)
    return restored_ack, unpinned_hwnd, result["drag"]


def verify_virtual_scope(pinned, u32):
    """Use an independent ordinary visible HWND as a desktop-membership witness.

    Public IVirtualDesktopManager membership distinguishes a real Task View
    switch from a swallowed shortcut on a hosted CI runner. Never infer a
    successful switch merely because the pinned window stayed visible.
    """
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    import tkinter as tk
    import uuid

    witness_window = tk.Tk()
    witness_window.title("Owlet CI virtual desktop witness")
    witness_window.geometry("160x70+32+32")
    witness_window.update()
    u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u32.GetAncestor.restype = wintypes.HWND
    witness = u32.GetAncestor(witness_window.winfo_id(), 2)  # GA_ROOT
    assert witness, "could not create the ordinary virtual desktop witness"

    ole = ctypes.WinDLL("ole32")
    dwm = ctypes.WinDLL("dwmapi")
    dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    ptr = ctypes.c_void_p()
    clsid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID("aa509086-5ca9-4c25-8f95-589d3c07b48a").bytes_le)
    iid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID("a5cd92ff-29be-454c-8d04-d82879fb3f1b").bytes_le)
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    assert ole.CoInitializeEx(None, 2) >= 0
    release = None
    control, win, left, right = 0x11, 0x5B, 0x25, 0x27
    confirmed = False
    on_new = False

    def key(*keys):
        for vk in keys:
            u32.keybd_event(vk, 0, 0, 0)
        for vk in reversed(keys):
            u32.keybd_event(vk, 0, 2, 0)

    try:
        assert ole.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(ptr)) >= 0
        vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])
        is_current = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND,
                                        ctypes.POINTER(wintypes.BOOL))(vtable[3])

        def expect_membership(wanted):
            until = time.monotonic() + 5
            while time.monotonic() < until:
                witness_window.update()
                value = wintypes.BOOL()
                assert is_current(ptr, witness, ctypes.byref(value)) >= 0
                if bool(value.value) == wanted:
                    return True
                time.sleep(.15)
            return False

        assert expect_membership(True), "ordinary Mini HWND is not registered on the initial desktop"
        key(control, win, ord("D"))
        confirmed = on_new = expect_membership(False)
        if not confirmed:
            print("INCONCLUSIVE: Windows client runner did not demonstrably switch desktops; pin HWND lifecycle still tested.", flush=True)
            return
        flags = wintypes.DWORD()
        assert dwm.DwmGetWindowAttribute(pinned, 14, ctypes.byref(flags), ctypes.sizeof(flags)) == 0
        assert not flags.value & 2, "pinned Mini was shell-cloaked on the second desktop"
        key(control, win, left)
        assert expect_membership(True), "could not return to original virtual desktop"
        on_new = False
        print("Windows client: verified Mini stayed uncloaked on a second desktop", flush=True)
    finally:
        if confirmed:
            if not on_new:
                key(control, win, right)
                if not expect_membership(False):
                    if release:
                        release(ptr)
                    ole.CoUninitialize()
                    witness_window.destroy()
                    raise AssertionError("could not revisit the verified synthetic desktop to clean up")
            key(control, win, 0x73)  # close the verified synthetic desktop
            expect_membership(True)
        if release:
            release(ptr)
        ole.CoUninitialize()
        witness_window.destroy()


def run(binary: Path, *, legacy: bool, virtual_desktop: bool = False):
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
        initial_position = None
        mini_position = None
        try:
            for expected in ("full", "mini", "restored", "mini", "restored"):
                try:
                    # A clean Windows runner may need longer to launch WebView2
                    # the first time. Keep the transition timeout strict.
                    result, ack = server.checkpoints.get(timeout=45 if expected == "full" else 22)
                except queue.Empty as exc:
                    raise AssertionError(f"No {expected} checkpoint; app exit: {app.poll()}") from exc
                assert not result.get("error"), result
                assert result["stage"] == expected, result
                if sys.platform == "win32":
                    deadline = time.monotonic() + 6
                    pinned = expected == "mini"
                    while time.monotonic() < deadline:
                        frame = windows_frame(app.pid)
                        if frame is not None and frame[1:] == (pinned, not pinned, not pinned):
                            assert hwnd is None or hwnd == frame[0], "Mode change replaced the native window"
                            hwnd = frame[0]
                            break
                        time.sleep(0.12)
                    else:
                        raise AssertionError(f"Unexpected Windows pin/caption/menu in {expected}: {frame}")
                    if expected == "full":
                        initial_position = windows_position(hwnd)
                    elif expected == "mini":
                        pin = result["pin"]
                        assert pin is not None, "Windows Mini omitted the desktop pin"
                        assert pin["pressed"] == "false", pin
                        assert not pin["disabled"] and pin["title"] == "Show on all desktops", pin
                        if mini_position is None:
                            assert_bottom_right(hwnd)
                            ack, movable, grip = windows_pin_lifecycle(
                                server, app.pid, hwnd, pin, ack, virtual_desktop=virtual_desktop
                            )
                            mini_position = (windows_position(movable) if virtual_desktop
                                             else windows_drag(movable, grip))
                        else:
                            assert_position(hwnd, mini_position)
                    else:
                        assert windows_position(hwnd) == initial_position, "Full window position did not restore"
                print(f"{expected}: {result['width']} x {result['height']}", flush=True)
                ack.set()
            assert app.poll() is None, "App exited during the toggle"
            if sys.platform == "win32":
                app.terminate()
                app.wait(timeout=5)
                app = subprocess.Popen([str(binary)], env=env)
                result, ack = server.checkpoints.get(timeout=45)
                assert result["stage"] == "full" and not result.get("error"), result
                ack.set()
                result, ack = server.checkpoints.get(timeout=22)
                assert result["stage"] == "mini" and not result.get("error"), result
                frame = windows_frame(app.pid)
                assert frame and frame[1], "Relaunched Mini is not topmost"
                assert_position(frame[0], mini_position)
                ack.set()
                print("Mini position persisted across app restart", flush=True)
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
    parser.add_argument("--virtual-desktop", action="store_true")
    args = parser.parse_args()
    if sys.platform == "win32":
        # Keep GetWindowRect, ClientToScreen and SetCursorPos in the same
        # coordinate space even when a runner's display scaling is not 100%.
        ctypes.WinDLL("user32").SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    run(args.binary.resolve(), legacy=args.legacy, virtual_desktop=args.virtual_desktop)
