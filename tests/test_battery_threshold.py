from datetime import UTC, datetime, timedelta

from app.models import OwletReading
from app.notifications import BATTERY_THRESHOLD_EVENT
from app.store import ReadingStore


async def test_battery_warning_crosses_once_and_stays_account_scoped(tmp_path):
    store = ReadingStore(tmp_path / "battery.sqlite")
    primary = (await store.create_account(email="main@example.test"))["id"]
    other = (await store.create_account(email="other@example.test"))["id"]
    start = datetime.now(UTC) - timedelta(seconds=90)

    async def add(second, battery, *, account=primary, **changes):
        await store.insert_reading(OwletReading(
            device_serial="same-id", recorded_at=start + timedelta(seconds=second),
            battery=battery, heart_rate=110, oxygen_saturation=98, **changes,
        ), account)

    async def events(account):
        rows = (await store.get_notifications(hours=None, account_id=account))["items"]
        return sorted((row["battery"], row["severity"]) for row in rows if row["event_type"] == BATTERY_THRESHOLD_EVENT)

    await add(0, 10, account=other)
    await add(1, 20)
    await add(2, 10)
    await add(3, 9)
    await add(4, 70, sock_disconnected=True, raw={"sock_disconnected": True})
    await add(5, 8)
    assert await events(primary) == [(10, "warning")]
    await add(6, 20)
    await add(7, 8, raw={"sample_device": True})
    assert await events(primary) == [(10, "warning")]
    await add(8, 8, charging=True)
    assert await events(primary) == [(10, "warning")]
    await add(9, 20)
    await add(10, 8)
    await add(11, 0)
    await add(-300, 5)
    assert await events(primary) == [(8, "warning"), (10, "warning")]
    assert await events(other) == []
