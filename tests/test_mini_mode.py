import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.models import normalize_reading
from app.owlet_history import HistoryMinute
from app.store import HISTORY_SOURCE
from tests.conftest import client_for, make_user


@pytest.mark.asyncio
async def test_mini_page_requires_session_and_only_returns_to_dashboard(app_bundle):
    app, _, auth = app_bundle
    _, token = await make_user(auth, "owner@example.test")
    with client_for(app) as anon:
        assert anon.get("/desktop/mini", follow_redirects=False).headers["location"] == "/login"
        assert anon.get("/api/mini").status_code == 401
    with client_for(app, token) as client:
        page = client.get("/desktop/mini", params={"return_to": "/rhythms?account=2&device=SOCK"})
        assert page.headers["cache-control"] == "no-store"
        assert 'href="/rhythms?account=2&amp;device=SOCK"' in page.text
        assert 'id="miniOxygen"' in page.text
        assert client.get("/mini.js").status_code == 200
        assert client.get("/mini.css").status_code == 200
        for invalid in ("//example.test/", "https://example.test/", "/\\example.test/", "/desktop"):
            page = client.get("/desktop/mini", params={"return_to": invalid})
            assert 'id="miniExpand" href="/"' in page.text


@pytest.mark.asyncio
async def test_mini_snapshot_uses_selected_live_sock_and_scopes_notifications(app_bundle):
    app, store, auth = app_bundle
    user, token = await make_user(auth, "owner@example.test")
    other, _ = await make_user(auth, "other@example.test")
    a = (await store.create_account(email="a@example.test", user_id=user["id"]))["id"]
    b = (await store.create_account(email="b@example.test", user_id=user["id"]))["id"]
    c = (await store.create_account(email="c@example.test", user_id=other["id"]))["id"]
    now = datetime.now(timezone.utc)

    async def put(account, device, seconds, oxygen):
        raw = {"oxygen_saturation": oxygen, "heart_rate": 140, "battery": 83,
               "last_updated": (now + timedelta(seconds=seconds)).isoformat()}
        await store.insert_reading(normalize_reading(raw, device), account_id=account)

    await put(a, "SOCK", -9, 97)
    inserted = await store.upsert_history_minutes(a, "SOCK", [
        HistoryMinute(now.replace(second=0, microsecond=0) + timedelta(minutes=3),
                      140, 94, None, None, {"source": HISTORY_SOURCE}),
    ])
    assert inserted == 1
    await put(a, "SECOND", -3, 98)
    await put(b, "SOCK", -1, 96)
    await put(c, "SOCK", -1, 95)
    for account, device, title in ((a, "SOCK", "Selected notice"), (a, "SECOND", "Other sock"),
                                   (c, "SOCK", "Private notice")):
        await store.insert_custom_notification(
            account_id=account, device_serial=device, recorded_at=now,
            event_type="low_oxygen", severity="critical", title=title, message="Synthetic",
        )

    with client_for(app, token) as client:
        assert client.get("/api/mini").status_code == 409
        assert client.get("/api/mini", params={"account": c}).status_code == 404
        selected = {"account": a, "device": "SOCK"}
        res = client.get("/api/mini", params=selected)
        assert res.headers["cache-control"] == "no-store"
        assert res.json()["reading"]["oxygen"] == 97
        assert res.json()["reading"]["battery"] == 83
        assert res.json()["latest_notification"]["title"] == "Selected notice"
        assert client.get("/api/mini", params={"account": a, "device": "UNKNOWN"}).json()["reading"] is None
        await put(a, "SOCK", 0, 0)
        assert not client.get("/api/mini", params=selected).json()["reading"]["reporting"]
        await store.disconnect_account(a, user_id=user["id"])
        assert client.get("/api/mini", params=selected).json()["reading"] is None


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_mini_client_freshness():
    suite = Path(__file__).with_name("mini_mode.test.cjs")
    result = subprocess.run(["node", "--test", str(suite)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
