from __future__ import annotations

from pathlib import Path
from typing import Any

from app.store import _WALConnection

MAX_SUBSCRIPTIONS_PER_USER = 20
PUSH_BATTERY = 1
PUSH_BASE_POWER = 2
PUSH_OXYGEN = 4
PUSH_MONITORING = 8
# New and upgraded subscriptions receive only the original two categories.
PUSH_DEFAULT_CATEGORIES = PUSH_BATTERY | PUSH_BASE_POWER
PUSH_ALL_CATEGORIES = PUSH_DEFAULT_CATEGORIES | PUSH_OXYGEN | PUSH_MONITORING


class PushStore:
    """Web Push subscriptions and delivery cooldowns. Shares the SQLite file
    with ReadingStore but only ever touches its own two tables."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._schema_ready = False

    def _connect(self):
        return _WALConnection(self.db_path)

    async def init(self) -> None:
        if self._schema_ready:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    endpoint TEXT NOT NULL UNIQUE,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    session_hash TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_success_at TEXT,
                    last_error TEXT,
                    event_mask INTEGER NOT NULL DEFAULT 3
                )
                """
            )
            cursor = await db.execute("PRAGMA table_info(push_subscriptions)")
            if "event_mask" not in {row[1] for row in await cursor.fetchall()}:
                await db.execute(
                    f"ALTER TABLE push_subscriptions ADD COLUMN event_mask INTEGER NOT NULL DEFAULT {PUSH_DEFAULT_CATEGORIES}"
                )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user ON push_subscriptions(user_id)"
            )
            # One row per (account, sock, event): when a push for it last went
            # out. Persisted so a restart cannot re-announce an ongoing event.
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS push_deliveries (
                    account_id INTEGER NOT NULL,
                    device_serial TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    PRIMARY KEY (account_id, device_serial, event_type)
                )
                """
            )
            await db.commit()
        self._schema_ready = True

    async def save_subscription(
        self,
        user_id: int,
        *,
        endpoint: str,
        p256dh: str,
        auth: str,
        label: str = "",
        session_hash: str | None = None,
    ) -> bool:
        """Store (or re-own) a device's subscription. A browser endpoint belongs
        to whoever subscribed from it last, and to the login session it was
        last seen in. False when the user is at the cap."""
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ? AND endpoint != ?",
                (user_id, endpoint),
            )
            row = await cursor.fetchone()
            if row and int(row[0]) >= MAX_SUBSCRIPTIONS_PER_USER:
                return False
            await db.execute(
                """
                INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, label, session_hash)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    user_id=excluded.user_id,
                    p256dh=excluded.p256dh,
                    auth=excluded.auth,
                    label=excluded.label,
                    session_hash=excluded.session_hash,
                    last_error=NULL,
                    event_mask=CASE WHEN push_subscriptions.user_id=excluded.user_id
                                    THEN push_subscriptions.event_mask ELSE ? END
                """,
                (user_id, endpoint, p256dh, auth, label, session_hash, PUSH_DEFAULT_CATEGORIES),
            )
            await db.commit()
        return True

    async def delete_subscription(self, endpoint: str, *, user_id: int | None = None) -> bool:
        """Remove one endpoint. With user_id, only if that user owns it."""
        await self.init()
        where, params = "endpoint = ?", [endpoint]
        if user_id is not None:
            where += " AND user_id = ?"
            params.append(user_id)
        async with self._connect() as db:
            cursor = await db.execute(f"DELETE FROM push_subscriptions WHERE {where}", params)
            await db.commit()
            return cursor.rowcount > 0

    async def delete_for_session(self, session_hash: str) -> int:
        """Signing out ends that device's pushes, even if its page never got
        the chance to say goodbye (stale tab, no JavaScript, offline)."""
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                "DELETE FROM push_subscriptions WHERE session_hash = ?", (session_hash,)
            )
            await db.commit()
            return cursor.rowcount

    async def get_subscription(self, endpoint: str, *, user_id: int) -> dict[str, Any] | None:
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT endpoint, p256dh, auth, event_mask FROM push_subscriptions WHERE endpoint = ? AND user_id = ?",
                (endpoint, user_id),
            )
            row = await cursor.fetchone()
        return _subscription_info(row) if row else None

    async def set_event_mask(
        self, endpoint: str, *, user_id: int, event_mask: int, preserve_mask: int = 0,
    ) -> int | None:
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE push_subscriptions SET event_mask = (event_mask & ?) | ? "
                "WHERE endpoint = ? AND user_id = ? RETURNING event_mask",
                (preserve_mask, event_mask, endpoint, user_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            await db.commit()
            return int(row[0]) if row else None

    async def subscriptions_for_account(self, account_id: int) -> list[dict[str, Any]]:
        """Devices of the user who owns this Owlet account — nobody else's."""
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT s.endpoint, s.p256dh, s.auth, s.event_mask
                FROM push_subscriptions s
                JOIN accounts a ON a.user_id = s.user_id
                WHERE a.id = ?
                ORDER BY s.id
                """,
                (account_id,),
            )
            rows = await cursor.fetchall()
        return [_subscription_info(row) for row in rows]

    async def allows_category(self, account_id: int, endpoint: str, category: int) -> bool:
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT 1 FROM push_subscriptions s
                JOIN accounts a ON a.user_id = s.user_id
                WHERE a.id = ? AND s.endpoint = ? AND (s.event_mask & ?) != 0
                """,
                (account_id, endpoint, category),
            )
            return await cursor.fetchone() is not None

    async def count_for_user(self, user_id: int) -> int:
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def record_result(self, endpoint: str, *, error: str | None) -> None:
        await self.init()
        async with self._connect() as db:
            if error is None:
                await db.execute(
                    "UPDATE push_subscriptions SET last_success_at = CURRENT_TIMESTAMP, last_error = NULL WHERE endpoint = ?",
                    (endpoint,),
                )
            else:
                await db.execute(
                    "UPDATE push_subscriptions SET last_error = ? WHERE endpoint = ?",
                    (error[:200], endpoint),
                )
            await db.commit()

    async def claim_delivery(
        self,
        account_id: int,
        device_serial: str,
        event_type: str,
        *,
        now: float,
        cooldown_seconds: float,
    ) -> bool:
        """Atomically take the right to announce this event. False while an
        earlier announcement is still inside its cooldown window."""
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                """
                INSERT INTO push_deliveries (account_id, device_serial, event_type, sent_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id, device_serial, event_type) DO UPDATE SET
                    sent_at=excluded.sent_at
                WHERE excluded.sent_at - push_deliveries.sent_at >= ?
                """,
                (account_id, device_serial, event_type, now, cooldown_seconds),
            )
            await db.commit()
            return cursor.rowcount > 0


def _subscription_info(row) -> dict[str, Any]:
    return {"endpoint": row[0], "keys": {"p256dh": row[1], "auth": row[2]}, "event_mask": row[3]}
