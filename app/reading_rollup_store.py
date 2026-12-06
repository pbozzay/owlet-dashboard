"""Persist account-scoped, reusable five-minute reading summaries."""

import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

from app.analytics import MAX_DURATION_GAP_SECONDS, _bucket_start
from app.config import account_timezone
from app.models import OwletReading
from app.reading_rollups import (
    STATS_VERSION,
    StatsWindow,
    decode_window,
    encode_window,
    summarize_readings,
)
from app.store import ReadingStore

WINDOW = timedelta(days=14)
READING_LIMIT = 300_000
DAILY_REFRESH_HOUR = 11
TARGET_LAG = timedelta(minutes=30)
# A reading's duration can depend on the next non-excluded reading after a
# boundary. The extra second accounts for truncation in _duration_to_next.
LOOKAHEAD = timedelta(seconds=MAX_DURATION_GAP_SECONDS + 1)
logger = logging.getLogger(__name__)


class ReadingRollups:
    def __init__(self, store: ReadingStore):
        self.store = store

    async def run(self) -> None:
        while True:
            try:
                await self.refresh(datetime.now(UTC))
            except Exception:
                logger.exception("Could not refresh reading rollups")
            await asyncio.sleep(60)

    async def refresh(self, now: datetime) -> None:
        """Catch up on startup, then refresh at 11:00 in each account's time zone."""
        for account in await self.store.list_accounts():
            prefs = account.get("dashboard_preferences") or {}
            local_now = now.astimezone(account_timezone(prefs))
            refresh_at = local_now.replace(hour=DAILY_REFRESH_HOUR, minute=0, second=0, microsecond=0)
            if local_now < refresh_at:
                refresh_at -= timedelta(days=1)
            cutoff = (refresh_at - TARGET_LAG).astimezone(UTC)
            try:
                await self._refresh_account(account["id"], cutoff)
            except Exception:
                logger.exception("Could not refresh reading rollups for account %s", account["id"])

    async def _refresh_account(self, account_id: int, cutoff: datetime) -> None:
        async with self.store._connect() as db:
            db.row_factory = sqlite3.Row
            cursor = await db.execute(
                """
                SELECT revision, saved_revision, refreshed_for, covered_from, covered_until
                FROM reading_rollups_v1 WHERE account_id = ?
                """,
                (account_id,),
            )
            saved = await cursor.fetchone()
        reusable = saved is not None and saved["saved_revision"] == saved["revision"]
        latest = await self._latest(account_id)
        if latest is None:
            return
        # The schedule is local, but saved buckets use the existing UTC grid.
        # Some zones have a 45-minute offset, so the local cutoff can split a bucket.
        end = _bucket_start(min(cutoff, latest - LOOKAHEAD), "30m")
        # Today's job may have run before the collector or history sync caught
        # up. Skip only if the saved snapshot already covers the current target.
        if (
            reusable
            and saved["refreshed_for"] >= cutoff.isoformat()
            and saved["covered_until"] == end.isoformat()
        ):
            return
        start = end - WINDOW
        start_key = start.isoformat()
        # Register the input range before reading it. Triggers advance the
        # revision if a concurrent import, correction or challenge changes it.
        async with self.store._connect() as db:
            cursor = await db.execute(
                """
                INSERT INTO reading_rollups_v1 (account_id, watch_from, watch_until)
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

        payload: StatsWindow = {}
        scan = start
        if reusable and saved_revision == revision == saved["revision"] + 1:
            previous_end = datetime.fromisoformat(saved["covered_until"])
            if saved["covered_from"] <= start_key and start <= previous_end <= end:
                async with self.store._connect() as db:
                    cursor = await db.execute(
                        "SELECT payload FROM reading_rollups_v1 WHERE account_id = ? AND revision = ?",
                        (account_id, revision),
                    )
                    previous = await cursor.fetchone()
                if previous is None:
                    return
                old = _decode(previous[0])
                if old is not None:
                    payload = {key: parts for key, parts in old.items() if key >= start_key}
                    scan = previous_end

        intervals = await self.store.get_oxygen_challenge_intervals(account_id=account_id)
        while scan < end:
            stop = min(scan + timedelta(days=1), end)
            stop_key = stop.isoformat()
            rows = await self._read(account_id, scan, stop + LOOKAHEAD)
            if rows is None:
                return
            stats = await asyncio.to_thread(summarize_readings, rows, intervals)
            payload.update((key, parts) for key, parts in stats.items() if key < stop_key)
            scan = stop

        serialized = await asyncio.to_thread(_encode, payload)
        async with self.store._connect() as db:
            await db.execute(
                """
                UPDATE reading_rollups_v1 SET saved_revision = revision, refreshed_for = ?,
                    covered_from = ?, covered_until = ?, watch_from = ?, watch_until = ?,
                    payload = ?
                WHERE account_id = ? AND revision = ?
                """,
                (
                    cutoff.isoformat(),
                    start_key,
                    end.isoformat(),
                    start_key,
                    (end + LOOKAHEAD).isoformat(),
                    serialized,
                    account_id,
                    revision,
                ),
            )
            await db.commit()

    async def _snapshot(self, account_id: int) -> tuple | None:
        async with self.store._connect() as db:
            cursor = await db.execute(
                """
                SELECT covered_from, covered_until, revision, payload
                FROM reading_rollups_v1
                WHERE account_id = ? AND saved_revision = revision
                """,
                (account_id,),
            )
            return await cursor.fetchone()

    async def read_window(
        self, account_id: int, start: datetime, end: datetime
    ) -> StatsWindow | None:
        """Return saved stats for a fully covered, five-minute-aligned UTC window.

        A missing/stale snapshot, unaligned window or unsaved live tail returns
        None. An empty dict means the window was covered but had no samples.
        An authenticated consumer must resolve account scope before using this.
        """
        if (
            start.utcoffset() != timedelta(0)
            or end.utcoffset() != timedelta(0)
            or start >= end
            or _bucket_start(start, "5m") != start
            or _bucket_start(end, "5m") != end
        ):
            return None
        saved = await self._snapshot(account_id)
        first, last = start.isoformat(), end.isoformat()
        if saved is None or first < saved[0] or last > saved[1]:
            return None
        return await asyncio.to_thread(select_window, saved[3], first, last)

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
        if len(rows) > READING_LIMIT or any(
            row.recorded_at.utcoffset() != timedelta(0) for row in rows
        ):
            return None
        return rows


def _encode(window: StatsWindow) -> str:
    return json.dumps(encode_window(window), separators=(",", ":"))


def _decode(payload: str) -> StatsWindow | None:
    try:
        data = json.loads(payload)
        if data.get("version") == STATS_VERSION:
            return decode_window(data)
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def select_window(payload: str, start: str, end: str) -> StatsWindow | None:
    stats = _decode(payload)
    if stats is None:
        return None
    return {key: parts for key, parts in stats.items() if start <= key < end}
