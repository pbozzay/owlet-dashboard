from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.analytics import build_rollups
from app.models import OwletReading
from app.owlet_history import HistoryMinute
from app.reading_rollup_store import ReadingRollups
from app.reading_rollups import (
    ReadingStats,
    combine_buckets,
    decode_window,
    encode_window,
    summarize_readings,
)
from app.rhythm_rollups import RhythmRollups, render_rhythms

MIDNIGHT = datetime(2026, 12, 3, tzinfo=UTC)


def sample(second, oxygen, *, source=None, **kwargs):
    return OwletReading(
        device_serial="synthetic",
        recorded_at=MIDNIGHT + timedelta(seconds=second),
        oxygen_saturation=oxygen,
        heart_rate=110,
        raw={"source": source} if source else {},
        **kwargs,
    )


def test_fractional_oxygen_threshold_and_bucket_boundary():
    rows = [sample(-5, 89.9), sample(5, 96), sample(4000, 98)]
    stats = summarize_readings(rows, [])
    for bucket in ("5m", "10m", "15m", "30m"):
        # Preserve anchoring at the earlier measurement and ignore long gaps.
        result = render_rhythms(stats, bucket, (90, 86))
        assert result == build_rollups(rows, bucket)
        assert result[0]["min_oxygen_saturation"] == 89.9
        assert result[0]["low_oxygen_seconds"] == 10
        assert result[1]["low_oxygen_seconds"] == 0
        assert result[1]["duration_seconds"] == 0
    restored = decode_window(encode_window(stats))
    assert restored == stats
    assert render_rhythms(restored, "30m", (89, 86))[0]["low_oxygen_seconds"] == 0


def test_partitions_and_weighted_stats_are_reusable_without_rhythms():
    live, imported = "live", "owlet_history_backfill"
    rows = [
        sample(0, 89.9, battery=83),
        sample(5, 87, battery=81),
        sample(310, 96, source=imported, skin_temperature=0),
        sample(320, 97, source=imported, skin_temperature=37.1),
        sample(330, 83, sock_off=True, battery=80),
        sample(355, 82, movement=11, sleep_state="15"),
    ]
    intervals = [(rows[1].recorded_at, rows[1].recorded_at)]
    stats = summarize_readings(rows, intervals)
    hour = combine_buckets(stats, 60)[MIDNIGHT.isoformat()]
    routine_live = hour[(live, False, False)]
    assert hour[(live, False, True)].seconds_below("oxygen_saturation", 90) == 305
    assert hour[(imported, False, False)].mean("oxygen_saturation") == 96.5
    assert hour[(live, True, False)].mean("battery") == 80
    assert routine_live.measures["oxygen_saturation"] == [2, 171.9, 82, 89.9]
    combined = ReadingStats()
    combined.merge(routine_live)
    combined.merge(hour[(imported, False, False)])
    assert combined.mean("oxygen_saturation") == pytest.approx((89.9 + 82 + 96 + 97) / 4)
    assert combined.measures["oxygen_saturation"][2:] == [82, 97]
    expected = rows[:1] + rows[2:]
    assert render_rhythms(stats, "30m", (90, 86)) == build_rollups(expected, "30m")


def test_repeated_local_hour_has_distinct_utc_keys():
    tz = ZoneInfo("America/Denver")
    a = datetime(2026, 11, 1, 1, 5, tzinfo=tz, fold=0).astimezone(UTC)
    b = datetime(2026, 11, 1, 1, 5, tzinfo=tz, fold=1).astimezone(UTC)
    assert a != b
    rows = [sample((x - MIDNIGHT).total_seconds(), oxygen) for x, oxygen in [(a, 89), (b, 96)]]
    assert list(summarize_readings(rows, [])) == [a.isoformat(), b.isoformat()]


@pytest.mark.asyncio
async def test_persisted_window_is_generic_and_scoped(app_bundle):
    _, store, _ = app_bundle
    account = await store.create_account(email="primary-stats@example.test")
    other = await store.create_account(email="other-stats@example.test")
    base = MIDNIGHT.replace(hour=9)
    start = (base - MIDNIGHT).total_seconds()
    for row in (sample(start + 180, 98), sample(start + 4 * 3600, 98)):
        await store.insert_reading(row, account_id=account["id"])
    assert (
        await store.upsert_history_minutes(
            account["id"],
            "synthetic",
            [HistoryMinute(base, 110, 89.9, 0, "8", {"source": "owlet_history_backfill"})],
        )
        == 1
    )
    await store.insert_reading(sample(start, 77), account_id=other["id"])
    rollups = RhythmRollups(store)
    await rollups.refresh(MIDNIGHT.replace(hour=13))
    # Use a reopened store to verify that provenance is persisted, not just in memory.
    reopened = type(store)(store.db_path)
    await reopened.init()
    read = ReadingRollups(reopened).read_window
    saved = await read(account["id"], base, base + timedelta(minutes=5))
    assert saved is not None
    stats = saved[base.isoformat()]
    imported = stats[("owlet_history_backfill", False, False)]
    assert imported.seconds_below("oxygen_saturation", 90) == 180
    assert imported.seconds_below("oxygen_saturation", 89.9) == 0
    assert stats[("live", False, False)].mean("oxygen_saturation") == 98
    assert await read(other["id"], base, base + timedelta(minutes=5)) is None
    assert (
        await read(account["id"], base + timedelta(seconds=2), base + timedelta(minutes=5)) is None
    )
    assert await read(account["id"], base + timedelta(hours=1), base + timedelta(hours=1, minutes=25)) == {}
    await reopened.insert_reading(sample(start, 85), account_id=account["id"])
    assert await read(account["id"], base, base + timedelta(minutes=5)) is None
