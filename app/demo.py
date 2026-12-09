"""Disposable, loopback-only demo. Never reads live credentials or history."""
from __future__ import annotations

import asyncio
import math
import random
import re
import socket
from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.config import Settings
from app.models import normalize_reading
from app.owlet_history import HistoryMinute
from app.store import HISTORY_SOURCE, ReadingStore

DEMO_ORIGIN = "http://localhost:8878"  # different cookie host from real 127.0.0.1
DESKTOP_ORIGIN = "http://127.0.0.1:8877"
DEVICE = "SAMPLE-SOCK-01"
INTERVAL = 5
SCENARIOS = {"normal", "drop", "disconnect", "low-battery"}
PAGES = {"/", "/night", "/rhythms", "/data", "/desktop/mini", "/desktop/mini/player"}
ASSETS = {"/theme.css", "/insights.js", "/mini.css", "/mini.js", "/logo.svg",
          "/favicon.ico", "/icon-32.png", "/icon-180.png", "/icon-192.png",
          "/icon-512.png", "/manifest.webmanifest", "/preview-today.png"}
READ_API = {"/api/health", "/api/me", "/api/accounts", "/api/history-settings",
            "/api/devices", "/api/device-info", "/api/readings", "/api/readings/window",
            "/api/summary", "/api/insights", "/api/rollups", "/api/notifications",
            "/api/widget", "/api/mini", "/api/events", "/api/oxygen-challenges"}


class SampleStream:
    def __init__(self, store: ReadingStore, *, seed: int = 52061):
        self.store = store
        self.rng = random.Random(seed)
        self.account_id = 0
        self.tick = 0
        self.scenario = "normal"
        self.remaining = 0
        self.lock = asyncio.Lock()

    async def seed(self, user_id: int, now: datetime) -> None:
        account = await self.store.create_account(
            email="sample@owlet.invalid", user_id=user_id, display_name="Sample sock",
        )
        self.account_id = int(account["id"])
        await self.store.update_account_preferences(
            self.account_id,
            dashboard_preferences={"baby_name": "Demo", "history_backfill_enabled": False},
            poll_interval_seconds=INTERVAL,
        )
        rng = random.Random(18091)
        end = now.replace(second=0, microsecond=0) - timedelta(minutes=2)
        rows = []
        for i in range(7 * 24 * 60):
            t = end - timedelta(minutes=7 * 24 * 60 - i - 1)
            night = t.hour >= 20 or t.hour < 7
            # Three reproducible dips plus nighttime/daytime drift.
            dip = (t.hour == 2 and 10 <= t.minute <= 12 and t.day % 2 == 0)
            hr = round((114 if night else 134) + 4 * math.sin(i / 19) + rng.uniform(-2, 2), 1)
            ox = round((88.5 if dip else 97.4) + rng.uniform(-.65, .65), 1)
            move = 3.0 if night else 30.0
            rows.append(HistoryMinute(
                t, hr, ox, move, "2" if night else "0",
                {"source": HISTORY_SOURCE, "sample_data": True,
                 "oxygen_min": ox, "oxygen_max": ox, "valid_samples": 12},
            ))
        await self.store.upsert_history_minutes(self.account_id, DEVICE, rows)
        await self.emit(now)

    async def emit(self, when: datetime | None = None, scenario: str | None = None) -> None:
        async with self.lock:
            if scenario is not None:
                if scenario not in SCENARIOS:
                    raise ValueError("Unknown sample scenario")
                self.scenario = scenario
                self.remaining = 4 if scenario != "normal" else 0
            t = self.tick
            self.tick += 1
            active = t % 120 >= 90
            phase = self.scenario
            # Use the production normalizer and writer. Notifications, charts,
            # device snapshots and offline masking see the same shape as live.
            raw = {
                "last_updated": (when or datetime.now(UTC)).isoformat(),
                "REAL_TIME_VITALS": {"value": {
                    "hr": round((127 if active else 114) + 4 * math.sin(t / 8)
                                + self.rng.uniform(-1, 1), 1),
                    "ox": 87.5 if phase == "drop" else round(97.5 + self.rng.uniform(-.6, .6), 1),
                    "bat": 8 if phase == "low-battery" else 78 - (t % 120) // 15,
                    "mv": 26 if active else 2,
                    "ss": "0" if active else "2",
                }},
                "sock_disconnected": phase == "disconnect",
                "low_oxygen_alert": phase == "drop",
                "low_battery_alert": phase == "low-battery",
                "sample_device": True,
            }
            await self.store.insert_reading(normalize_reading(raw, DEVICE), self.account_id)
            if self.remaining:
                self.remaining -= 1
                if not self.remaining:
                    self.scenario = "normal"

    async def run(self) -> None:
        while True:
            await asyncio.sleep(INTERVAL)
            await self.emit()


def create_sample_app(db: Path, *, ticking: bool = True, desktop_exit: bool = False):
    # Import here: main's default ASGI instance must not create a sample DB.
    from app.main import create_app

    if db.exists():
        raise ValueError("Sample data needs a fresh database path")
    settings = Settings(
        _env_file=None, database_path=db, desktop_mode=False, seed_default_admin=False,
        owlet_email=None, owlet_password=None, owlet_share_token=None, history_backfill=False,
    )
    store = ReadingStore(db)
    app = create_app(store=store, settings=settings, start_poller=False)
    stream = SampleStream(store)
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(instance):
        async with original_lifespan(instance):
            # No login, pass-through cookies or real-user session. This user
            # exists only in the disposable sample configuration and DB.
            user = await instance.state.auth_store.create_user("sample@owlet.invalid", "!")
            await stream.seed(int(user["id"]), datetime.now(UTC))
            instance.state.sample_user = user
            task = asyncio.create_task(stream.run()) if ticking else None
            try:
                yield
            finally:
                instance.state.sample_user = None
                if task is not None:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    app.router.lifespan_context = lifespan
    app.state.sample_stream = stream

    @app.middleware("http")
    async def isolate(request: Request, call_next):
        path = request.url.path
        if request.headers.get("host") != "localhost:8878" or not request.client or request.client.host not in {"127.0.0.1", "::1"}:
            return Response(status_code=403)
        if request.method == "GET" and path in PAGES | ASSETS | READ_API:
            pass
        elif (request.method == "POST" and path in {"/sample/scenario", "/api/notifications/read"}
              and request.headers.get("origin") == DEMO_ORIGIN):
            pass
        else:
            return Response(status_code=404)
        response = await call_next(request)
        if path in PAGES and response.headers.get("content-type", "").startswith("text/html"):
            body = b"".join([part async for part in response.body_iterator]).decode()
            # Set the mode before dashboard scripts can request or ping OS notifications.
            marker = "<script>window.__OWLET_SAMPLE_DATA__=true;</script>"
            if "</head>" in body:
                body = body.replace("</head>", marker + "</head>", 1)
            else:
                body = re.sub(r"<body\b[^>]*>", lambda m: m[0] + marker, body, count=1)
            mini = path.startswith("/desktop/mini")
            controls = "" if mini else (
                '<form action="/sample/scenario" method="post" style="display:inline-flex;gap:.35rem;flex-wrap:wrap;margin-left:.5rem">'
                '<button name="name" value="normal">Normal / recover</button>'
                '<button name="name" value="drop">Oxygen drop</button>'
                '<button name="name" value="disconnect">Disconnect</button>'
                '<button name="name" value="low-battery">Low battery</button></form>'
            )
            exit_link = f' <a href="{DESKTOP_ORIGIN}/desktop" style="color:inherit">Exit sample mode</a>' if desktop_exit and not mini else ""
            ribbon = ('<aside role="status" style="padding:.28rem .55rem;background:#fef3c7;'
                      'color:#412904;font:600 12px system-ui">SAMPLE DATA · No real sock'
                      f'{exit_link}{controls}</aside>')
            body = re.sub(r"<body\b[^>]*>", lambda m: m[0] + ribbon, body, count=1)
            return HTMLResponse(body, status_code=response.status_code, headers={"Cache-Control": "no-store"})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/sample/scenario", include_in_schema=False)
    async def sample_scenario(request: Request):
        name = (await request.form()).get("name")
        if not isinstance(name, str) or name not in SCENARIOS:
            raise HTTPException(status_code=400, detail="Unknown sample scenario")
        await stream.emit(scenario=name)
        return RedirectResponse("/", status_code=303)

    return app


class _SampleServer(uvicorn.Server):
    def capture_signals(self):
        # A second server in the desktop collector's event loop must not
        # replace the real server's SIGINT/SIGTERM handlers.
        return nullcontext()


class DesktopSampleHost:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.server: _SampleServer | None = None
        self.task: asyncio.Task | None = None
        self.temp: TemporaryDirectory | None = None
        self.listener: socket.socket | None = None

    async def open(self) -> str:
        async with self.lock:
            if self.task and not self.task.done() and self.server and self.server.started:
                return DEMO_ORIGIN + "/"
            await self.close()
            self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                # Prebind this exact socket: never redirect into another
                # process that already happens to listen on the demo port.
                self.listener.bind(("127.0.0.1", 8878))
                self.temp = TemporaryDirectory(prefix="owlet-sample-data-")
                sample = create_sample_app(Path(self.temp.name) / "sample.sqlite", desktop_exit=True)
                self.server = _SampleServer(uvicorn.Config(
                    sample, lifespan="on", proxy_headers=False, log_level="warning",
                ))
                self.task = asyncio.create_task(self.server.serve(sockets=[self.listener]))
                for _ in range(200):
                    if self.server.started:
                        return DEMO_ORIGIN + "/"
                    if self.task.done():
                        await self.task
                        break
                    await asyncio.sleep(.05)
                raise RuntimeError("Sample server failed to start")
            except (Exception, asyncio.CancelledError):
                await self.close()
                raise

    async def close(self) -> None:
        if self.server:
            self.server.should_exit = True
        if self.task:
            with suppress(asyncio.TimeoutError, asyncio.CancelledError, RuntimeError):
                await asyncio.wait_for(self.task, timeout=4)
        if self.listener:
            self.listener.close()
        if self.temp:
            self.temp.cleanup()
        self.server = self.task = self.listener = self.temp = None


def main():
    with TemporaryDirectory(prefix="owlet-sample-data-") as temp:
        print("Sample data only: http://localhost:8878", flush=True)
        uvicorn.run(create_sample_app(Path(temp) / "sample.sqlite"),
                    host="127.0.0.1", port=8878, proxy_headers=False)


if __name__ == "__main__":
    main()
