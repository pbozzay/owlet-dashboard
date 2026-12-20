"""Alerts that used to be lost: repeated dips, failed writes, long outages."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.models import OwletReading
from app.poller import Poller
from app.store import ReadingStore

START = datetime(2026, 1, 10, 1, 0, tzinfo=UTC)


@pytest.fixture
async def watched(tmp_path, monkeypatch):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="alert@example.test")
    await store.update_account_preferences(
        account["id"], dashboard_preferences={"o2_alert_threshold": 90}
    )
    poller = Poller(store, read_once=None, account_id=account["id"])
    loop = asyncio.get_running_loop()
    base = loop.time()
    clock = {"minutes": 0.0}
    monkeypatch.setattr(loop, "time", lambda: base + clock["minutes"] * 60)

    async def measure(minutes, oxygen):
        clock["minutes"] = minutes
        await poller._check_custom_alert(OwletReading(
            device_serial="SAMPLE", recorded_at=START + timedelta(minutes=minutes),
            heart_rate=120, oxygen_saturation=oxygen, battery=80,
        ))

    async def alerts():
        items = (await store.get_notifications(hours=None, account_ids=[account["id"]]))["items"]
        return sorted(n["title"] for n in items if n["event_type"] == "custom_low_oxygen")

    return store, account["id"], measure, alerts


@pytest.mark.asyncio
async def test_a_second_dip_that_outlasts_the_limit_is_announced(watched):
    _store, _account, measure, alerts = watched
    await measure(0, 88)
    await measure(2, 96)
    for minute in (5, 7, 9):
        await measure(minute, 85)
    assert await alerts() == ["O2 dipped to 88%"]          # still one per ten minutes
    for minute in (11, 12, 30, 240):
        await measure(minute, 84)
    assert await alerts() == ["O2 dipped to 84%", "O2 dipped to 88%"]   # and only once


@pytest.mark.asyncio
async def test_a_second_dip_that_recovers_within_the_limit_is_not(watched):
    _store, _account, measure, alerts = watched
    for minute, oxygen in ((0, 88), (2, 96), (5, 85), (7, 97), (11, 96), (20, 97)):
        await measure(minute, oxygen)
    assert await alerts() == ["O2 dipped to 88%"]


@pytest.mark.asyncio
async def test_a_failed_write_is_retried_with_the_next_reading(watched, monkeypatch):
    store, _account, measure, alerts = watched
    write = store.insert_custom_notification

    async def locked(**_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "insert_custom_notification", locked)
    with pytest.raises(RuntimeError):
        await measure(0, 88)
    monkeypatch.setattr(store, "insert_custom_notification", write)
    await measure(0.1, 87)
    assert await alerts() == ["O2 dipped to 87%"]


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["LOW_OX_ALRT", "low_oxygen_alert"])
@pytest.mark.parametrize(("gap", "announced"), [(timedelta(minutes=10), 0), (timedelta(hours=1), 0), (timedelta(minutes=61), 1)])
async def test_a_condition_still_present_after_a_long_outage_is_announced(watched, flag, gap, announced):
    store, account, _measure, _alerts = watched

    def flagged(when):
        return OwletReading(device_serial="SAMPLE", recorded_at=when, heart_rate=120,
                            oxygen_saturation=84, battery=80, raw={flag: True})

    assert [event.event_type for event in await store.insert_reading(flagged(START), account_id=account)] == ["low_oxygen"]
    assert [event.event_type for event in await store.insert_reading(flagged(START + gap), account_id=account)] == ["low_oxygen"] * announced
