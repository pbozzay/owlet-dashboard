import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.analytics import build_rollups, resolve_o2_thresholds
from app.main import create_app
from app.models import OwletReading
from app.rhythm_rollups import BUCKETS, RhythmRollups
from tests.conftest import client_for, make_user
from tests.conftest import test_settings as settings_for_test


@pytest.mark.asyncio
async def test_rhythm_refresh_uses_account_timezones(app_bundle, monkeypatch):
    _, store, _ = app_bundle
    eastern = await store.create_account(email="east@example.test")
    offset = await store.create_account(email="offset@example.test")
    utc = await store.create_account(email="utc@example.test")
    await store.update_account_preferences(eastern["id"], dashboard_preferences={
        "timezone": "America/New_York", "tz_offset_minutes": -300,
    })
    await store.update_account_preferences(offset["id"], dashboard_preferences={
        "tz_offset_minutes": 345,
    })
    rollups = RhythmRollups(store)
    cutoffs = {}

    async def capture_cutoff(account_id, cutoff):
        cutoffs[account_id] = cutoff

    monkeypatch.setattr(rollups, "_refresh_account", capture_cutoff)
    # Before the 11 a.m. local refresh, retain yesterday's cutoff.
    # New York jumps from UTC-5 to UTC-4 on this day.
    await rollups.refresh(datetime(2026, 3, 8, 14, 59, 59, tzinfo=UTC))
    assert cutoffs == {
        eastern["id"]: datetime(2026, 3, 7, 15, 30, tzinfo=UTC),
        offset["id"]: datetime(2026, 3, 8, 4, 45, tzinfo=UTC),
        utc["id"]: datetime(2026, 3, 8, 10, 30, tzinfo=UTC),
    }
    await rollups.refresh(datetime(2026, 3, 8, 15, tzinfo=UTC))
    assert cutoffs[eastern["id"]] == datetime(2026, 3, 8, 14, 30, tzinfo=UTC)

    # UTC+05:45 passes 11 a.m. local at 05:15 UTC, not at a UTC hour boundary.
    await rollups.refresh(datetime(2026, 3, 8, 5, 14, 59, tzinfo=UTC))
    assert cutoffs[offset["id"]] == datetime(2026, 3, 7, 4, 45, tzinfo=UTC)
    await rollups.refresh(datetime(2026, 3, 8, 5, 15, tzinfo=UTC))
    assert cutoffs[offset["id"]] == datetime(2026, 3, 8, 4, 45, tzinfo=UTC)


@pytest.mark.asyncio
async def test_rhythm_rollups_match_live_api_across_boundaries_and_refresh(app_bundle, monkeypatch):
    _, store, auth = app_bundle
    user, session = await make_user(auth, "rhythms@example.test")
    account = await store.create_account(email="sock@example.test", user_id=user["id"])
    other = await store.create_account(email="other@example.test", user_id=user["id"])
    account_id = account["id"]
    scheduled = datetime(2026, 11, 25, 11, 1, tzinfo=UTC)
    cutoff = scheduled - timedelta(minutes=31)
    latest = scheduled + timedelta(hours=3, seconds=11)
    start = latest - timedelta(days=14)

    async def insert(when, oxygen=96, owner=account_id):
        await store.insert_reading(
            OwletReading(device_serial="synthetic", recorded_at=when, heart_rate=120,
                         oxygen_saturation=oxygen, sleep_state="8"),
            account_id=owner,
        )

    for when in (
        start - timedelta(seconds=5), start, start + timedelta(seconds=5),
        start + timedelta(minutes=15), cutoff - timedelta(seconds=5),
        cutoff, cutoff + timedelta(seconds=5), latest,
    ):
        await insert(when)
    await insert(cutoff - timedelta(seconds=10), oxygen=70, owner=other["id"])

    thresholds = resolve_o2_thresholds(None)
    saved = RhythmRollups(store)
    await saved.refresh(scheduled)
    readings = await store.get_analysis_readings(hours=336, account_id=account_id)
    expected = {bucket: build_rollups(readings, bucket) for bucket in BUCKETS}

    # Reopen the database to check persistence and require the API to read only
    # the explicit live ranges, never the full 336-hour window.
    reopened = type(store)(store.db_path)
    await reopened.init()
    original = reopened.get_analysis_readings

    async def read_live_ranges(**kwargs):
        assert kwargs["hours"] is None and kwargs["start"] is not None
        return await original(**kwargs)

    monkeypatch.setattr(reopened, "get_analysis_readings", read_live_ranges)
    app = create_app(store=reopened, auth_store=auth, settings=settings_for_test(), start_poller=False)
    with client_for(app, session) as client:
        for bucket in BUCKETS:
            response = client.get("/api/rollups", params={
                "account": account_id, "bucket": bucket, "hours": 336,
            })
            assert response.status_code == 200
            assert response.json()["rollups"] == expected[bucket]

    await insert(latest + timedelta(seconds=5))
    assert await saved.get(account_id, "30m", thresholds) is not None

    # Old corrections invalidate the snapshot; thresholds are only a read-time choice.
    await insert(cutoff - timedelta(seconds=5), oxygen=87)
    assert await saved.get(account_id, "30m", thresholds) is None
    await store.update_account_preferences(account_id, dashboard_preferences={"o2_warn_threshold": 92})
    await saved.refresh(scheduled)
    new_thresholds = (92, thresholds[1])
    readings = await store.get_analysis_readings(hours=336, account_id=account_id)
    assert await saved.get(account_id, "30m", new_thresholds) == build_rollups(
        readings, "30m", o2_warn=92
    )

    # A settings change by itself must not scan the raw historical window.
    with monkeypatch.context() as unchanged:
        async def unexpected_read(**kwargs):
            pytest.fail("threshold changes must not invalidate historical stats")
        unchanged.setattr(store, "get_analysis_readings", unexpected_read)
        await saved.refresh(scheduled)
    assert await saved.get(account_id, "30m", thresholds) == build_rollups(readings, "30m")

    await insert(latest + timedelta(days=1))
    original = store.get_analysis_readings

    async def read_new_history(**kwargs):
        assert kwargs["start"] >= cutoff
        return await original(**kwargs)

    with monkeypatch.context() as incremental:
        incremental.setattr(store, "get_analysis_readings", read_new_history)
        await saved.refresh(scheduled + timedelta(days=1))

    readings = await store.get_analysis_readings(hours=336, account_id=account_id)
    assert await saved.get(account_id, "30m", new_thresholds) == build_rollups(
        readings, "30m", o2_warn=92
    )

    await store.create_oxygen_challenge(start_time=cutoff, end_time=cutoff + timedelta(seconds=10),
                                       account_id=account_id)
    assert await saved.get(account_id, "30m", new_thresholds) is None
    await saved.refresh(scheduled + timedelta(days=1))
    filtered = await store.exclude_challenge_readings(readings, account_id=account_id)
    assert await saved.get(account_id, "30m", new_thresholds) == build_rollups(
        filtered, "30m", o2_warn=92
    )


@pytest.mark.asyncio
async def test_identical_history_update_does_not_invalidate_snapshot(app_bundle):
    from app.owlet_history import HistoryMinute

    _, store, _ = app_bundle
    account = await store.create_account(email="repeat-import@example.test")
    account_id = account["id"]
    cutoff = datetime(2026, 12, 5, 10, 30, tzinfo=UTC)
    await store.insert_reading(
        OwletReading(device_serial="synthetic", recorded_at=cutoff + timedelta(hours=1),
                     heart_rate=110, oxygen_saturation=96, sleep_state="8"),
        account_id=account_id,
    )
    def minute(oxygen):
        return HistoryMinute(recorded_at=cutoff - timedelta(days=3), heart_rate=110,
                             oxygen_saturation=oxygen, movement=0, sleep_state="8",
                             raw={"source": "owlet_history_backfill"})

    assert await store.upsert_history_minutes(account_id, "synthetic", [minute(96)]) == 1
    rollups = RhythmRollups(store)
    await rollups.refresh(cutoff + timedelta(hours=1))
    before = await rollups.get(account_id, "30m", (90, 86))
    assert before is not None

    assert await store.upsert_history_minutes(account_id, "synthetic", [minute(96)]) == 1
    assert await rollups.get(account_id, "30m", (90, 86)) == before

    assert await store.upsert_history_minutes(account_id, "synthetic", [minute(82)]) == 1
    assert await rollups.get(account_id, "30m", (90, 86)) is None
    await rollups.refresh(cutoff + timedelta(hours=1))
    rows = await store.get_analysis_readings(hours=336, account_id=account_id)
    assert await rollups.get(account_id, "30m", (90, 86)) == build_rollups(rows, "30m")


@pytest.mark.asyncio
async def test_empty_oxygen_challenge_page_does_not_read_vitals(app_bundle, monkeypatch):
    _, store, _ = app_bundle
    account = await store.create_account(email="no-challenges@example.test")

    async def unexpected_read(**kwargs):
        pytest.fail("No vitals are needed when this challenge page is empty")

    monkeypatch.setattr(store, "get_analysis_readings", unexpected_read)
    assert await store.get_oxygen_challenges(hours=336, account_id=account["id"]) == {
        "items": [], "total": 0, "limit": 100, "offset": 0,
    }


@pytest.mark.asyncio
async def test_rollup_first_load_and_refresh_with_concurrent_collection(app_bundle, monkeypatch):
    app, store, auth = app_bundle
    user, session = await make_user(auth, "collecting@example.test")
    account = await store.create_account(email="collector-sock@example.test", user_id=user["id"])
    account_id = account["id"]
    cutoff = datetime(2026, 12, 5, 10, 30, tzinfo=UTC)
    refresh_at = cutoff + timedelta(hours=1)
    latest = refresh_at - timedelta(seconds=10)
    saved = RhythmRollups(store)

    async def insert(when, oxy=96):
        await store.insert_reading(
            OwletReading(device_serial="synthetic", recorded_at=when, heart_rate=120,
                         oxygen_saturation=oxy, sleep_state="8"),
            account_id=account_id,
        )

    async def expected(bucket):
        rows = await store.get_analysis_readings(hours=336, account_id=account_id)
        return build_rollups(rows, bucket)

    for timestamp in (cutoff - timedelta(days=1), cutoff - timedelta(seconds=5), cutoff, latest):
        await insert(timestamp)

    uncached = await expected("5m")
    assert await saved.get(account_id, "5m", (90, 86)) is None
    with client_for(app, session) as client:
        response = client.get("/api/rollups", params={"bucket": "5m", "hours": 336,
                                                       "account": account_id})
        assert response.status_code == 200
        assert response.json()["rollups"] == uncached

    original = saved._read

    async def overlap(refresh_time, *writes):
        captured = asyncio.Event()
        resume = asyncio.Event()

        async def read(account_id, start, end=None):
            rows = await original(account_id, start, end)
            captured.set()
            await resume.wait()
            return rows

        with monkeypatch.context() as race:
            race.setattr(saved, "_read", read)
            task = asyncio.create_task(saved.refresh(refresh_time))
            try:
                await asyncio.wait_for(captured.wait(), timeout=5)
                for when, oxygen in writes:
                    await asyncio.wait_for(insert(when, oxygen), timeout=5)
            finally:
                resume.set()
                await task

    # Collection can continue while the initial snapshot is building, and the
    # new below-threshold readings appear in the raw tail using the same rules.
    await overlap(refresh_at, (latest + timedelta(seconds=5), 84), (refresh_at, 96))
    for bucket in BUCKETS:
        assert await saved.get(account_id, bucket, (90, 86)) == await expected(bucket)

    tomorrow = refresh_at + timedelta(days=1)
    await insert(tomorrow - timedelta(seconds=10))
    # A normal tail write doesn't invalidate the range, but a late reading in
    # the new snapshot range must reject the in-progress publish.
    await overlap(tomorrow, (tomorrow - timedelta(seconds=5), 87),
                  (cutoff + timedelta(hours=2), 82))
    assert await saved.get(account_id, "5m", (90, 86)) is None
    await saved.refresh(tomorrow)
    for bucket in BUCKETS:
        assert await saved.get(account_id, bucket, (90, 86)) == await expected(bucket)


@pytest.mark.asyncio
async def test_refresh_catches_up_same_day_after_collection_resumes(app_bundle, monkeypatch):
    _, store, _ = app_bundle
    account = await store.create_account(email="resumed@example.test")
    account_id = account["id"]
    cutoff = datetime(2026, 12, 5, 10, 30, tzinfo=UTC)
    now = cutoff + timedelta(hours=1)
    service = RhythmRollups(store)

    async def insert(at, oxygen=96):
        await store.insert_reading(
            OwletReading(
                device_serial="synthetic", recorded_at=at,
                heart_rate=115, oxygen_saturation=oxygen, sleep_state="8",
            ),
            account_id=account_id,
        )

    await insert(now - timedelta(days=20))
    await service.refresh(now)
    stale = await service._snapshot(account_id)
    assert stale is not None and stale[1] < (cutoff - timedelta(days=14)).isoformat()

    # Late history and then normal collection land outside the stale
    # snapshot's watched range. They don't invalidate it via SQLite triggers.
    await insert(cutoff - timedelta(days=1), 85)
    await insert(cutoff - timedelta(days=1) + timedelta(seconds=5))
    await insert(now)
    assert await service._snapshot(account_id) == stale
    assert await service.get(account_id, "30m", (90, 86)) is None

    await service.refresh(now + timedelta(minutes=1))
    current = await service._snapshot(account_id)
    assert current is not None and current[1] == cutoff.isoformat()
    readings = await store.get_analysis_readings(hours=336, account_id=account_id)
    for bucket in BUCKETS:
        assert await service.get(account_id, bucket, (90, 86)) == build_rollups(readings, bucket)

    # A stable cutoff does not rescan old data every minute, even as live
    # readings continue to arrive.
    await insert(now + timedelta(minutes=2))

    async def no_rescan(*args, **kwargs):
        pytest.fail("A current snapshot must not rescan history")

    monkeypatch.setattr(service, "_read", no_rescan)
    await service.refresh(now + timedelta(minutes=2))
    assert await service._snapshot(account_id) == current


@pytest.mark.asyncio
async def test_11_am_refresh_keeps_raw_tail_until_lookahead_is_available(app_bundle):
    _, store, _ = app_bundle
    account = await store.create_account(email="refresh-boundary@example.test")
    account_id = account["id"]
    at = datetime(2026, 12, 5, 11, tzinfo=UTC)
    cutoff = at - timedelta(minutes=30)
    service = RhythmRollups(store)

    async def insert(when, oxygen=96):
        await store.insert_reading(
            OwletReading(
                recorded_at=when, device_serial="synthetic",
                heart_rate=110, oxygen_saturation=oxygen, sleep_state="8",
            ),
            account_id,
        )

    await insert(cutoff - timedelta(seconds=5), 84)
    await insert(cutoff + timedelta(seconds=5))
    await insert(at)
    await service.refresh(at)
    first = await service._snapshot(account_id)
    assert first is not None and first[1] == (cutoff - timedelta(minutes=30)).isoformat()

    await insert(at + timedelta(seconds=5))
    await service.refresh(at + timedelta(minutes=1))
    advanced = await service._snapshot(account_id)
    assert advanced is not None and advanced[1] == cutoff.isoformat()
    rows = await store.get_analysis_readings(hours=336, account_id=account_id)
    for bucket in BUCKETS:
        result = await service.get(account_id, bucket, (90, 86))
        assert result == build_rollups(rows, bucket)
        assert sum(row["critical_oxygen_seconds"] for row in result) == 10
