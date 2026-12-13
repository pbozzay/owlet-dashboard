"""A database that already has push subscriptions from before oxygen alerts
existed must keep working: CREATE TABLE IF NOT EXISTS does not add a column."""
import sqlite3

import pytest

from app.push_store import PushStore

OLD_SCHEMA = """
CREATE TABLE push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    session_hash TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_success_at TEXT,
    last_error TEXT
)
"""
ENDPOINT = "https://web.push.apple.com/QExisting-device"


@pytest.mark.asyncio
async def test_existing_subscriptions_gain_the_oxygen_choice_switched_off(tmp_path):
    path = tmp_path / "owlet.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(OLD_SCHEMA)
        db.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, user_id INTEGER)")
        db.execute("INSERT INTO accounts (id, user_id) VALUES (1, 7)")
        db.execute(
            "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) VALUES (7, ?, 'key', 'auth')",
            (ENDPOINT,),
        )

    store = PushStore(path)
    await store.init()

    # The device is still subscribed, and nobody opted it in on its behalf.
    assert await store.oxygen_alerts_enabled(ENDPOINT, user_id=7) is False
    assert [row["endpoint"] for row in await store.subscriptions_for_account(1)] == [ENDPOINT]
    assert await store.subscriptions_for_account(1, oxygen_only=True) == []

    assert await store.set_oxygen_alerts(ENDPOINT, user_id=7, enabled=True) is True
    assert [row["endpoint"] for row in await store.subscriptions_for_account(1, oxygen_only=True)] == [ENDPOINT]

    # Starting again (a second store on the same file) changes nothing.
    again = PushStore(path)
    await again.init()
    assert await again.oxygen_alerts_enabled(ENDPOINT, user_id=7) is True
