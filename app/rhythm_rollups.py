"""Saved, exact Rhythms rollups with a live tail."""

import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

from app.analytics import (
    MAX_DURATION_GAP_SECONDS,
    Bucket,
    _bucket_start,
    build_rollups,
    resolve_o2_thresholds,
)
from app.config import account_timezone
from app.models import OwletReading
from app.store import ReadingStore

BUCKETS: tuple[Bucket, ...] = ("5m", "10m", "15m", "30m")
WINDOW = timedelta(days=14)
READING_LIMIT = 300_000
# A reading's duration can depend on the next non-excluded reading after a
# boundary. The extra second accounts for truncation in _duration_to_next.
LOOKAHEAD = timedelta(seconds=MAX_DURATION_GAP_SECONDS + 1)
logger = logging.getLogger(__name__)


class RhythmRollups:
    def __init__(self, store: ReadingStore):
        self.store = store

    async def run(self) -> None:
        while True:
            try:
                await self.refresh(datetime.now(UTC))
            except Exception:
                logger.exception("Could not refresh Rhythms rollups")
            await asyncio.sleep(60)

    async def refresh(self, now: datetime) -> None:
        """Catch up on startup, then refresh at 12:31 in each account's time zone."""
        for account in await self.store.list_accounts():
            prefs = account.get("dashboard_preferences") or {}
            local_now = now.astimezone(account_timezone(prefs))
            noon = local_now.replace(hour=12, minute=0, second=0, microsecond=0)
            if local_now < noon + timedelta(minutes=31):
                noon -= timedelta(days=1)
            thresholds = resolve_o2_thresholds(prefs)
            try:
                await self._refresh_account(account["id"], noon.astimezone(UTC), thresholds)
            except Exception:
                logger.exception("Could not refresh Rhythms rollups for account %s", account["id"])

    async def _refresh_account(
        self, account_id: int, noon: datetime, thresholds: tuple[int, int]
    ) -> None:
        async with self.store._connect() as db:
            db.row_factory = sqlite3.Row
            cursor = await db.execute(
                """
                SELECT revision, saved_revision, refreshed_for, covered_from, covered_until, warn, critical
                FROM rhythm_rollups WHERE account_id = ?
                """,
                (account_id,),
            )
            saved = await cursor.fetchone()
        reusable = (
            saved is not None
            and saved["saved_revision"] == saved["revision"]
            and (saved["warn"], saved["critical"]) == thresholds
        )
        if reusable and saved["refreshed_for"] >= noon.isoformat():
            return

        latest = await self._latest(account_id)
        if latest is None:
            return
        # The schedule is local, but saved buckets use the existing UTC grid.
        # Some zones have a 45-minute offset, so local noon can split a bucket.
        end = _bucket_start(min(noon, latest - LOOKAHEAD), "30m")
        start = end - WINDOW
        start_key = start.isoformat()
        # Register the input range before reading it. Triggers advance the
        # revision if a concurrent import, correction or challenge changes it.
        async with self.store._connect() as db:
            cursor = await db.execute(
                """
                INSERT INTO rhythm_rollups (account_id, watch_from, watch_until)
                SELECT id, ?, ? FROM accounts WHERE id = ?
                ON CONFLICT(account_id) DO UPDATE SET
                    watch_from = MIN(watch_from, excluded.watch_from),
                    watch_until = MAX(watch_until, excluded.watch_until),
                    revision = revision + 1,
                    saved_revision = CASE WHEN saved_revision = revision
                                          THEN revision + 1 ELSE saved_revision END
                RETURNING revision, saved_revision
                """,
                (start_key, (end + LOOKAHEAD).isoformat(), account_id),
            )
            reserved = await cursor.fetchone()
            await cursor.close()
            await db.commit()
        if reserved is None:
            return
        revision, saved_revision = reserved

        payload: dict[Bucket, list[dict]] = {bucket: [] for bucket in BUCKETS}
        scan = start
        if reusable and saved_revision == revision == saved["revision"] + 1:
            previous_end = datetime.fromisoformat(saved["covered_until"])
            if saved["covered_from"] <= start_key and start <= previous_end <= end:
                async with self.store._connect() as db:
                    cursor = await db.execute(
                        "SELECT payload FROM rhythm_rollups WHERE account_id = ? AND revision = ?",
                        (account_id, revision),
                    )
                    previous = await cursor.fetchone()
                if previous is None:
                    return
                payload = {
                    bucket: [row for row in rows if row["bucket_start"] >= start_key]
                    for bucket, rows in json.loads(previous[0]).items()
                }
                scan = previous_end

        while scan < end:
            stop = min(scan + timedelta(days=1), end)
            stop_key = stop.isoformat()
            rows = await self._read(account_id, scan, stop + LOOKAHEAD)
            if rows is None:
                return
            for bucket in BUCKETS:
                rollups = await asyncio.to_thread(
                    build_rollups, rows, bucket, o2_warn=thresholds[0], o2_critical=thresholds[1]
                )
                payload[bucket].extend(
                    row for row in rollups if row["bucket_start"] < stop_key
                )
            scan = stop

        serialized = await asyncio.to_thread(json.dumps, payload, separators=(",", ":"))
        async with self.store._connect() as db:
            await db.execute(
                """
                UPDATE rhythm_rollups SET saved_revision = revision, refreshed_for = ?,
                    covered_from = ?, covered_until = ?, watch_from = ?, watch_until = ?,
                    warn = ?, critical = ?, payload = ?
                WHERE account_id = ? AND revision = ?
                """,
                (
                    noon.isoformat(), start_key, end.isoformat(),
                    start_key, (end + LOOKAHEAD).isoformat(),
                    *thresholds, serialized, account_id, revision,
                ),
            )
            await db.commit()

    async def get(
        self, account_id: int, bucket: Bucket, thresholds: tuple[int, int]
    ) -> list[dict] | None:
        """Return saved history plus live edges, or None to use the normal API path."""
        async with self.store._connect() as db:
            cursor = await db.execute(
                """
                SELECT covered_from, covered_until, revision, json_extract(payload, ?)
                FROM rhythm_rollups
                WHERE account_id = ? AND saved_revision = revision AND warn = ? AND critical = ?
                """,
                (f'$."{bucket}"', account_id, *thresholds),
            )
            saved = await cursor.fetchone()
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
        first_bucket = _bucket_start(start, bucket)
        first_complete = first_bucket
        rollups: list[dict] = []
        if first_bucket != start:
            first_complete += timedelta(minutes=int(bucket.removesuffix("m")))
            first_complete_key = first_complete.isoformat()
            edge = await self._read(account_id, start, first_complete + LOOKAHEAD)
            if edge is None:
                return None
            rollups.extend(
                row for row in build_rollups(edge, bucket, o2_warn=thresholds[0], o2_critical=thresholds[1])
                if row["bucket_start"] < first_complete_key
            )
        tail = await self._read(account_id, end)
        if tail is None:
            return None

        async with self.store._connect() as db:
            # Keep the existing cap on raw readings for unusually dense accounts.
            cursor = await db.execute(
                "SELECT 1 FROM readings WHERE account_id = ? AND recorded_at >= ? LIMIT 1 OFFSET ?",
                (account_id, start.isoformat(), READING_LIMIT),
            )
            if await cursor.fetchone() is not None:
                return None
            cursor = await db.execute(
                "SELECT revision FROM rhythm_rollups WHERE account_id = ?", (account_id,)
            )
            if await cursor.fetchone() != (revision,):
                return None

        first_complete_key = first_complete.isoformat()
        rollups.extend(row for row in json.loads(payload) if row["bucket_start"] >= first_complete_key)
        rollups.extend(await asyncio.to_thread(
            build_rollups, tail, bucket, o2_warn=thresholds[0], o2_critical=thresholds[1]
        ))
        return rollups

    async def _latest(self, account_id: int) -> datetime | None:
        value = await self.store._latest_timestamp(account_id=account_id)
        latest = datetime.fromisoformat(value) if value else None
        if latest is not None and latest.utcoffset() == timedelta(0):
            return latest
        return None

    async def _read(
        self, account_id: int, start: datetime, end: datetime | None = None
    ) -> list[OwletReading] | None:
        rows = await self.store.get_analysis_readings(
            hours=None, start=start, end=end, limit=READING_LIMIT + 1, account_id=account_id
        )
        if len(rows) > READING_LIMIT or any(row.recorded_at.utcoffset() != timedelta(0) for row in rows):
            return None
        return await self.store.exclude_challenge_readings(rows, account_id=account_id)
