"""Derive the existing Rhythms graph payload from shared reading summaries."""

import asyncio
from datetime import datetime, timedelta
from typing import Any

from app.analytics import (
    AWAKE_STATE,
    MOVEMENT_AWAKE_THRESHOLD,
    SLEEP_STATES,
    Bucket,
    _bucket_label,
    _bucket_start,
)
from app.models import HISTORY_SOURCE, OwletReading
from app.reading_rollup_store import LOOKAHEAD, READING_LIMIT, WINDOW, ReadingRollups, select_window
from app.reading_rollups import ReadingStats, StatsWindow, combine_buckets, summarize_readings

BUCKETS: tuple[Bucket, ...] = ("5m", "10m", "15m", "30m")


class RhythmRollups(ReadingRollups):
    async def get(
        self, account_id: int, bucket: Bucket, thresholds: tuple[int, int]
    ) -> list[dict] | None:
        """Render the legacy Rhythms payload from shared stats and raw live edges."""
        saved = await self._snapshot(account_id)
        if saved is None:
            return None
        latest = await self._latest(account_id)
        if latest is None:
            return None
        start = latest - WINDOW
        covered_from, covered_until, revision, payload = saved
        if start.isoformat() < covered_from or start.isoformat() >= covered_until:
            return None
        end = datetime.fromisoformat(covered_until)
        first_complete = _bucket_start(start, bucket)
        if first_complete != start:
            first_complete += timedelta(minutes=int(bucket.removesuffix("m")))
        intervals = await self.store.get_oxygen_challenge_intervals(account_id=account_id)
        edge = []
        if first_complete != start:
            edge = await self._read(account_id, start, first_complete + LOOKAHEAD)
            if edge is None:
                return None
        tail = await self._read(account_id, end)
        if tail is None:
            return None

        async with self.store._connect() as db:
            # Preserve the raw endpoint's cap for unusually dense accounts.
            cursor = await db.execute(
                "SELECT 1 FROM readings WHERE account_id = ? AND recorded_at >= ? LIMIT 1 OFFSET ?",
                (account_id, start.isoformat(), READING_LIMIT),
            )
            if await cursor.fetchone() is not None:
                return None
            cursor = await db.execute(
                "SELECT revision FROM reading_rollups_v1 WHERE account_id = ?", (account_id,)
            )
            if await cursor.fetchone() != (revision,):
                return None

        return await asyncio.to_thread(
            _render,
            payload,
            first_complete.isoformat(),
            covered_until,
            edge,
            tail,
            intervals,
            bucket,
            thresholds,
        )


def _render(
    payload: str,
    first: str,
    last: str,
    edge: list[OwletReading],
    tail: list[OwletReading],
    intervals: list[tuple[datetime, datetime]],
    bucket: Bucket,
    thresholds: tuple[int, int],
) -> list[dict] | None:
    stats = select_window(payload, first, last)
    if stats is None:
        return None
    stats.update(
        (key, parts) for key, parts in summarize_readings(edge, intervals).items() if key < first
    )
    stats.update(summarize_readings(tail, intervals))
    return render_rhythms(stats, bucket, thresholds)


def _avg(stat: ReadingStats, name: str) -> float | None:
    value = stat.mean(name)
    return None if value is None else round(value, 2)


def _device_avg(valid: ReadingStats, offline: ReadingStats, name: str) -> float | None:
    a = valid.measures.get(name, [0, 0])
    b = offline.measures.get(name, [0, 0])
    count = a[0] + b[0]
    return round((a[1] + b[1]) / count, 2) if count else None


def _extremum(valid: ReadingStats, name: str, index: int) -> float | None:
    measure = valid.measures.get(name)
    return None if measure is None else float(measure[index])


def _sleep(valid: ReadingStats, state: str) -> int:
    return valid.sleep.get(state, [0, 0])[1]



def render_rhythms(
    window: StatsWindow, bucket: Bucket, thresholds: tuple[int, int]
) -> list[dict[str, Any]]:
    """Legacy chart contract. The saved layer does not use these thresholds or labels."""
    rows = []
    for key, parts in sorted(combine_buckets(window, int(bucket.removesuffix("m"))).items()):
        valid, offline = ReadingStats(), ReadingStats()
        live_oxygen_samples = backfill_oxygen_samples = 0
        for (source, is_offline, challenge), stat in parts.items():
            if not is_offline and not challenge:
                count = stat.measures.get("oxygen_saturation", [0])[0]
                if source == HISTORY_SOURCE:
                    backfill_oxygen_samples += count
                else:
                    live_oxygen_samples += count
            if not challenge:
                (offline if is_offline else valid).merge(stat)
        if not valid.samples and not offline.samples:
            continue

        moving = [
            counts
            for value, counts in valid.distributions.get("movement", {}).items()
            if value >= MOVEMENT_AWAKE_THRESHOLD
        ]
        rows.append(
            {
                "bucket": bucket,
                "bucket_start": key,
                "bucket_label": _bucket_label(datetime.fromisoformat(key), bucket),
                "samples": valid.samples,
                "total_samples": valid.samples + offline.samples,
                "offline_samples": offline.samples,
                "offline_seconds": offline.routine_seconds,
                "live_oxygen_samples": live_oxygen_samples,
                "backfill_oxygen_samples": backfill_oxygen_samples,
                "avg_battery": _device_avg(valid, offline, "battery"),
                "avg_signal_strength": _device_avg(valid, offline, "signal_strength"),
                "avg_heart_rate": _avg(valid, "heart_rate"),
                "avg_oxygen_saturation": _avg(valid, "oxygen_saturation"),
                "min_oxygen_saturation": _extremum(valid, "oxygen_saturation", 2),
                "low_oxygen_seconds": valid.seconds_below(
                    "oxygen_saturation", thresholds[0], routine=True
                ),
                "critical_oxygen_seconds": valid.seconds_below(
                    "oxygen_saturation", thresholds[1], routine=True
                ),
                "avg_movement": _avg(valid, "movement"),
                "max_movement": _extremum(valid, "movement", 3),
                "avg_skin_temperature": _avg(valid, "positive_skin_temperature"),
                "min_skin_temperature": _extremum(valid, "positive_skin_temperature", 2),
                "max_skin_temperature": _extremum(valid, "positive_skin_temperature", 3),
                "movement_seconds": sum(x[2] for x in moving),
                "movement_samples": sum(x[0] for x in moving),
                "movement_awake_threshold": MOVEMENT_AWAKE_THRESHOLD,
                "sleep_seconds": sum(_sleep(valid, s) for s in SLEEP_STATES),
                "light_sleep_seconds": _sleep(valid, "8"),
                "deep_sleep_seconds": _sleep(valid, "15"),
                "awake_seconds": _sleep(valid, AWAKE_STATE),
                "duration_seconds": valid.routine_seconds,
                "total_duration_seconds": valid.routine_seconds + offline.routine_seconds,
            }
        )
    return rows
