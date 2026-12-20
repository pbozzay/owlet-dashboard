from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from app.models import HISTORY_SOURCE as HISTORY_SOURCE
from app.models import OwletReading, raw_alert_mask_has, raw_flag_active
from app.notifications import (
    BATTERY_THRESHOLD,
    NotificationEvent,
    battery_threshold_event,
    extract_notifications,
    valid_battery_percent,
)
from app.oxygen_challenges import (
    challenge_analysis,
    challenge_time,
    parse_time,
    reading_in_any_period,
)
from app.quality import is_offline_reading

# Two readings further apart than this are not one continuous episode.
ALERT_CONTINUITY_LIMIT = timedelta(hours=1)


# Columns _row_to_analysis_reading expects, in order: everything analytics and
# exports need without materializing each reading's full raw payload.
_ANALYSIS_COLUMNS = """device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                       movement, sleep_state, skin_temperature,
                       json_extract(raw_json, '$.sock_disconnected'),
                       json_extract(raw_json, '$.SOCK_DISCON_ALRT.value'),
                       json_extract(raw_json, '$.sock_off'),
                       json_extract(raw_json, '$.SOCK_OFF.value'),
                       json_extract(raw_json, '$.alerts_mask'),
                       battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging,
                       json_extract(raw_json, '$.source')"""


# Per-reading raw storage keeps only what changes and what downstream code
# reads back: the REAL_TIME_VITALS value string (the actual sensor payload),
# the alert flags/mask (notification re-derivation + json_extract queries),
# and the sock/base state flags. The static Ayla envelope — ~86% of every
# payload, byte-identical across readings — lives once in device_snapshots.
_SLIM_RAW_KEYS = (
    "alerts_mask",
    "critical_oxygen_alert",
    "low_oxygen_alert",
    "LOW_OX_ALRT",  # Legacy Owlet alias used for episode continuity.
    "high_oxygen_alert",
    "critical_battery_alert",
    "low_battery_alert",
    "low_heart_rate_alert",
    "high_heart_rate_alert",
    "lost_power_alert",
    "wellness_alert",
    "sock_disconnected",
    "sock_off",
    "sock_connection",
    "base_station_on",
    "alert_paused_status",
    "readings_flag",
    "monitoring_start_time",
    "sample_data",
    "sample_device",
)

# Properties whose values change reading-to-reading; everything else in the
# payload is static device/config state that belongs in the snapshot.
_DYNAMIC_PAYLOAD_KEYS = frozenset(
    (*_SLIM_RAW_KEYS, "REAL_TIME_VITALS", "MOBILE_VITALS", "MONITORING_SUMMARY",
     "RED_ALERT_SUMMARY", "last_updated", "battery", "battery_percentage",
     "battery_minutes", "heart_rate", "oxygen_saturation", "oxygen_10_av",
     "movement", "movement_bucket", "signal_strength", "skin_temperature",
     "sleep_state", "charging", "ALRT_PAUSE_CMD", "BATTERY_STATUS",
     "BASE_MON_STATUS", "base_battery_status", "LOW_INTEG_READ")
)


def slim_raw(raw: dict[str, Any]) -> dict[str, Any]:
    if not raw:
        return {}
    slim: dict[str, Any] = {}
    rtv = raw.get("REAL_TIME_VITALS")
    value = rtv.get("value") if isinstance(rtv, dict) else rtv
    if isinstance(value, str | dict) and value:
        slim["REAL_TIME_VITALS"] = {"value": value}
    for key in _SLIM_RAW_KEYS:
        if key in raw:
            scalar = raw[key]
            if isinstance(scalar, dict) and "value" in scalar:
                scalar = scalar.get("value")
            if scalar is not None:
                slim[key] = scalar
    return slim


def snapshot_signature(raw: dict[str, Any]) -> str:
    """Stable fingerprint of the payload's static portion. When it changes
    (firmware update, settings change, new base), we re-store the snapshot."""
    static: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _DYNAMIC_PAYLOAD_KEYS:
            continue
        if isinstance(value, dict):
            value = {
                k: v
                for k, v in value.items()
                if k not in ("data_updated_at", "key", "acked_at", "ack_status",
                             "ack_message", "generated_at")
            }
        static[key] = value
    return json.dumps(static, sort_keys=True, default=str)


class ReadingStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._schema_ready = False
        self._snapshot_signatures: dict[tuple[int, str], str] = {}

    def _connect(self):
        """WAL + busy-timeout on every connection: long analytic reads must not
        lock out the 5s poller writes (or vice versa)."""
        return _WALConnection(self.db_path)

    async def init(self) -> None:
        if self._schema_ready:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    email TEXT NOT NULL DEFAULT '',
                    region TEXT NOT NULL DEFAULT 'world',
                    display_name TEXT NOT NULL DEFAULT 'Default account',
                    api_token TEXT,
                    api_token_expiry REAL,
                    refresh_token TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    dashboard_preferences TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_validated_at TEXT
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    device_serial TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    heart_rate REAL,
                    oxygen_saturation REAL,
                    battery REAL,
                    movement REAL,
                    sleep_state TEXT,
                    skin_temperature REAL,
                    raw_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    battery_minutes REAL,
                    movement_bucket REAL,
                    oxygen_10_av REAL,
                    signal_strength REAL,
                    charging INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_readings_recorded_at ON readings(recorded_at)"
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS device_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    device_serial TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(account_id, device_serial)
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    device_serial TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    heart_rate REAL,
                    oxygen_saturation REAL,
                    battery REAL,
                    sleep_state TEXT,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    read_at TEXT
                )
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_notifications_recorded_at ON notifications(recorded_at)"
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS oxygen_challenges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT,
                    label TEXT NOT NULL DEFAULT 'Oxygen challenge',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_oxygen_challenges_start ON oxygen_challenges(start_time)"
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS care_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    method TEXT NOT NULL DEFAULT '',
                    amount_ml REAL,
                    duration_min REAL
                )
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_care_events_account_at ON care_events(account_id, at)"
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            await self._ensure_account_schema(db)
            await self._ensure_reading_rollup_schema(db)
            await self._ensure_notification_backfill(db)
            await db.commit()
        self._schema_ready = True

    async def _ensure_reading_rollup_schema(self, db: aiosqlite.Connection) -> None:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reading_rollups_v1 (
                account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                revision INTEGER NOT NULL DEFAULT 0,
                saved_revision INTEGER NOT NULL DEFAULT -1,
                watch_from TEXT NOT NULL,
                watch_until TEXT NOT NULL,
                refreshed_for TEXT,
                covered_from TEXT,
                covered_until TEXT,
                payload TEXT
            )
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS delete_account_reading_rollups_v1
            AFTER DELETE ON accounts
            BEGIN
                DELETE FROM reading_rollups_v1 WHERE account_id = OLD.id;
            END
        """)
        # Catch imports and corrections even when they write directly to SQLite.
        # Ordinary new samples in the live tail do not invalidate the history.
        for table in ("readings", "oxygen_challenges"):
            for event, rows in (
                ("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))
            ):
                conditions = []
                for row in rows:
                    condition = f"account_id = {row}.account_id"
                    if table == "readings":
                        condition += (
                            f" AND {row}.recorded_at >= watch_from"
                            f" AND {row}.recorded_at < watch_until"
                        )
                    conditions.append(f"({condition})")
                when = ""
                trigger = f"invalidate_reading_rollup_v1_{table}_{event.lower()}"
                if table == "readings" and event == "UPDATE":
                    # Identical history imports still count as imports, but do not dirty rollups.
                    columns = (
                        "account_id", "device_serial", "recorded_at", "heart_rate",
                        "oxygen_saturation", "battery", "movement", "sleep_state",
                        "skin_temperature", "raw_json", "signal_strength", "charging",
                        "battery_minutes", "movement_bucket", "oxygen_10_av",
                    )
                    when = "WHEN " + " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in columns)
                await db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS {trigger}
                    AFTER {event} ON {table}
                    {when}
                    BEGIN
                        UPDATE reading_rollups_v1 SET revision = revision + 1
                        WHERE {" OR ".join(conditions)};
                    END
                """)

    async def _ensure_account_schema(self, db: aiosqlite.Connection) -> None:
        await self._ensure_account_preference_schema(db)
        default_account_id = await self._legacy_default_account_id(db)
        await self._ensure_readings_account_schema(db, default_account_id)
        await self._ensure_readings_vitals_columns(db)
        await self._ensure_care_event_columns(db)
        await self._ensure_notifications_account_schema(db, default_account_id)
        await self._ensure_challenges_account_schema(db, default_account_id)
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_readings_account_device_time_unique "
            "ON readings(account_id, device_serial, recorded_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_readings_account_recorded_at "
            "ON readings(account_id, recorded_at)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_account_device_event_unique "
            "ON notifications(account_id, device_serial, recorded_at, event_type)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_account_recorded_at "
            "ON notifications(account_id, recorded_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_oxygen_challenges_account_start "
            "ON oxygen_challenges(account_id, start_time)"
        )

    async def _legacy_default_account_id(self, db: aiosqlite.Connection) -> int:
        """Existing first account, or create one ONLY if legacy rows need an owner."""
        cursor = await db.execute("SELECT id FROM accounts ORDER BY id ASC LIMIT 1")
        row = await cursor.fetchone()
        if row:
            return int(row[0])
        for table in ("readings", "notifications", "oxygen_challenges"):
            cursor = await db.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)
            )
            exists_row = await cursor.fetchone()
            if exists_row and exists_row[0]:
                cursor = await db.execute(f"SELECT COUNT(*) FROM {table}")
                count_row = await cursor.fetchone()
                if count_row and int(count_row[0]) > 0:
                    insert = await db.execute(
                        "INSERT INTO accounts (email, region, display_name, status, updated_at) "
                        "VALUES ('', 'world', 'Default account', 'active', CURRENT_TIMESTAMP)"
                    )
                    return int(insert.lastrowid)
        return 0  # fresh database: no account rows created

    async def _ensure_account_preference_schema(self, db: aiosqlite.Connection) -> None:
        columns = await self._table_columns(db, "accounts")
        if "dashboard_preferences" not in columns:
            await db.execute("ALTER TABLE accounts ADD COLUMN dashboard_preferences TEXT NOT NULL DEFAULT '{}'")
        if "user_id" not in columns:
            await db.execute("ALTER TABLE accounts ADD COLUMN user_id INTEGER")
        if "poll_interval_seconds" not in columns:
            await db.execute("ALTER TABLE accounts ADD COLUMN poll_interval_seconds INTEGER")
        if "owlet_password" not in columns:
            # Only populated in desktop mode, so a dead refresh token never
            # strands a single-user local install. Never exposed via the API.
            await db.execute("ALTER TABLE accounts ADD COLUMN owlet_password TEXT")

    async def _ensure_care_event_columns(self, db: aiosqlite.Connection) -> None:
        columns = await self._table_columns(db, "care_events")
        for name, decl in (
            ("method", "TEXT NOT NULL DEFAULT ''"),
            ("amount_ml", "REAL"),
            ("duration_min", "REAL"),
        ):
            if name not in columns:
                await db.execute(f"ALTER TABLE care_events ADD COLUMN {name} {decl}")

    async def _ensure_readings_vitals_columns(self, db: aiosqlite.Connection) -> None:
        columns = await self._table_columns(db, "readings")
        for name, decl in (
            ("battery_minutes", "REAL"),
            ("movement_bucket", "REAL"),
            ("oxygen_10_av", "REAL"),
            ("signal_strength", "REAL"),
            ("charging", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                await db.execute(f"ALTER TABLE readings ADD COLUMN {name} {decl}")

    async def _table_columns(self, db: aiosqlite.Connection, table: str) -> list[str]:
        cursor = await db.execute(f"PRAGMA table_info({table})")
        rows = await cursor.fetchall()
        return [str(row[1]) for row in rows]

    async def _table_sql(self, db: aiosqlite.Connection, table: str) -> str:
        cursor = await db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))
        row = await cursor.fetchone()
        return str(row[0] or "") if row else ""

    async def _ensure_readings_account_schema(self, db: aiosqlite.Connection, default_account_id: int) -> None:
        columns = await self._table_columns(db, "readings")
        table_sql = await self._table_sql(db, "readings")
        needs_rebuild = "account_id" not in columns or "UNIQUE(device_serial, recorded_at)" in table_sql
        if not needs_rebuild:
            await db.execute("UPDATE readings SET account_id = ? WHERE account_id IS NULL", (default_account_id,))
            return
        await db.execute("ALTER TABLE readings RENAME TO readings_legacy_accounts_migration")
        await db.execute(
            """
            CREATE TABLE readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                device_serial TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                heart_rate REAL,
                oxygen_saturation REAL,
                battery REAL,
                movement REAL,
                sleep_state TEXT,
                skin_temperature REAL,
                raw_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        legacy_columns = await self._table_columns(db, "readings_legacy_accounts_migration")
        account_expr = "account_id" if "account_id" in legacy_columns else str(default_account_id)
        await db.execute(
            f"""
            INSERT INTO readings (
                id, account_id, device_serial, recorded_at, heart_rate, oxygen_saturation,
                battery, movement, sleep_state, skin_temperature, raw_json, created_at
            )
            SELECT id, {account_expr}, device_serial, recorded_at, heart_rate, oxygen_saturation,
                   battery, movement, sleep_state, skin_temperature, raw_json, created_at
            FROM readings_legacy_accounts_migration
            """
        )
        await db.execute("DROP TABLE readings_legacy_accounts_migration")

    async def _ensure_notifications_account_schema(self, db: aiosqlite.Connection, default_account_id: int) -> None:
        columns = await self._table_columns(db, "notifications")
        if "read_at" not in columns:
            await db.execute("ALTER TABLE notifications ADD COLUMN read_at TEXT")
        table_sql = await self._table_sql(db, "notifications")
        needs_rebuild = "account_id" not in columns or "UNIQUE(device_serial, recorded_at, event_type)" in table_sql
        if not needs_rebuild:
            await db.execute("UPDATE notifications SET account_id = ? WHERE account_id IS NULL", (default_account_id,))
            return
        await db.execute("ALTER TABLE notifications RENAME TO notifications_legacy_accounts_migration")
        await db.execute(
            """
            CREATE TABLE notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                device_serial TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                heart_rate REAL,
                oxygen_saturation REAL,
                battery REAL,
                sleep_state TEXT,
                details_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                read_at TEXT
            )
            """
        )
        legacy_columns = await self._table_columns(db, "notifications_legacy_accounts_migration")
        account_expr = "account_id" if "account_id" in legacy_columns else str(default_account_id)
        await db.execute(
            f"""
            INSERT INTO notifications (
                id, account_id, device_serial, recorded_at, event_type, severity, title, message,
                heart_rate, oxygen_saturation, battery, sleep_state, details_json, created_at
            )
            SELECT id, {account_expr}, device_serial, recorded_at, event_type, severity, title, message,
                   heart_rate, oxygen_saturation, battery, sleep_state, details_json, created_at
            FROM notifications_legacy_accounts_migration
            """
        )
        await db.execute("DROP TABLE notifications_legacy_accounts_migration")

    async def _ensure_challenges_account_schema(self, db: aiosqlite.Connection, default_account_id: int) -> None:
        columns = await self._table_columns(db, "oxygen_challenges")
        if "account_id" in columns:
            await db.execute("UPDATE oxygen_challenges SET account_id = ? WHERE account_id IS NULL", (default_account_id,))
            return
        await db.execute("ALTER TABLE oxygen_challenges ADD COLUMN account_id INTEGER")
        await db.execute("UPDATE oxygen_challenges SET account_id = ? WHERE account_id IS NULL", (default_account_id,))

    async def list_accounts(self, user_id: int | None = None) -> list[dict[str, Any]]:
        await self.init()
        where = "WHERE user_id = ?" if user_id is not None else ""
        params: list[Any] = [user_id] if user_id is not None else []
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT id, email, region, display_name, api_token, api_token_expiry,
                       refresh_token, status, dashboard_preferences,
                       created_at, updated_at, last_validated_at, user_id, poll_interval_seconds,
                       owlet_password
                FROM accounts
                {where}
                ORDER BY id ASC
                """,
                params,
            )
            rows = await cursor.fetchall()
        return [self._row_to_account(row) for row in rows]

    async def create_account(
        self,
        *,
        email: str,
        user_id: int | None = None,
        region: str = "world",
        display_name: str | None = None,
        api_token: str | None = None,
        api_token_expiry: float | None = None,
        refresh_token: str | None = None,
        status: str = "active",
        owlet_password: str | None = None,
    ) -> dict[str, Any]:
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                """
                INSERT INTO accounts (
                    user_id, email, region, display_name, api_token, api_token_expiry,
                    refresh_token, status, owlet_password, updated_at, last_validated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """,
                (
                    user_id,
                    email,
                    region or "world",
                    display_name or email or "Owlet account",
                    api_token,
                    api_token_expiry,
                    refresh_token,
                    status,
                    owlet_password,
                ),
            )
            await db.commit()
            account_id = int(cursor.lastrowid)
        return await self.get_account(account_id)

    async def delete_account(self, account_id: int, user_id: int | None = None) -> int:
        """Remove a linked Owlet account and everything collected under it.
        Scoped by user_id when given so one tenant can't delete another's."""
        await self.init()
        async with self._connect() as db:
            if user_id is not None:
                cursor = await db.execute(
                    "SELECT 1 FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id)
                )
                if await cursor.fetchone() is None:
                    return 0
            for table in ("readings", "notifications", "oxygen_challenges",
                          "care_events", "device_snapshots"):
                try:
                    await db.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
                except Exception:  # a table may not exist on very old DBs
                    pass
            cursor = await db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            await db.commit()
            return cursor.rowcount or 0

    async def disconnect_account(self, account_id: int, user_id: int | None = None) -> int:
        """Log an Owlet account out: clear its stored credentials and mark it
        disconnected, but KEEP all collected history. Re-linking the same login
        later finds this row by email and reactivates it with its data intact.
        Scoped by user_id when given."""
        await self.init()
        async with self._connect() as db:
            if user_id is not None:
                cursor = await db.execute(
                    "SELECT 1 FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id)
                )
                if await cursor.fetchone() is None:
                    return 0
            cursor = await db.execute(
                """
                UPDATE accounts
                SET api_token = NULL, api_token_expiry = NULL, refresh_token = NULL,
                    owlet_password = NULL, status = 'disconnected',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (account_id,),
            )
            await db.commit()
            return cursor.rowcount or 0

    async def get_account(self, account_id: int, user_id: int | None = None) -> dict[str, Any]:
        await self.init()
        where = "WHERE id = ?"
        params: list[Any] = [account_id]
        if user_id is not None:
            where += " AND user_id = ?"
            params.append(user_id)
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT id, email, region, display_name, api_token, api_token_expiry,
                       refresh_token, status, dashboard_preferences,
                       created_at, updated_at, last_validated_at, user_id, poll_interval_seconds,
                       owlet_password
                FROM accounts
                {where}
                """,
                params,
            )
            row = await cursor.fetchone()
        if not row:
            raise KeyError(account_id)
        return self._row_to_account(row)

    async def update_account_profile(
        self,
        account_id: int,
        *,
        email: str,
        region: str = "world",
        display_name: str | None = None,
    ) -> None:
        await self.init()
        async with self._connect() as db:
            await db.execute(
                """
                UPDATE accounts
                SET email = ?, region = ?, display_name = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (email, region or "world", display_name or email or "Owlet account", account_id),
            )
            await db.commit()

    async def update_account_preferences(
        self,
        account_id: int,
        *,
        display_name: str | None = None,
        dashboard_preferences: dict[str, Any] | None = None,
        poll_interval_seconds: int | None = None,
        reset_baby_overrides: bool = False,
    ) -> dict[str, Any]:
        await self.init()
        current = await self.get_account(account_id)
        assignments: list[str] = []
        values: list[Any] = []
        if display_name is not None:
            cleaned = display_name.strip()
            if cleaned:
                assignments.append("display_name = ?")
                values.append(cleaned)
        if poll_interval_seconds is not None:
            assignments.append("poll_interval_seconds = ?")
            values.append(int(poll_interval_seconds))
        if dashboard_preferences is not None or reset_baby_overrides:
            merged_preferences = _deep_merge_preferences(
                dict(current.get("dashboard_preferences") or {}),
                dashboard_preferences or {},
            )
            # A deliberately cleared baby field still overrides imported data.
            for key in ("baby_name", "birth_date", "baby_pronouns"):
                if dashboard_preferences is not None and key in dashboard_preferences:
                    merged_preferences[key] = dashboard_preferences[key]
            if reset_baby_overrides:
                for key in ("baby_name", "birth_date", "baby_pronouns"):
                    merged_preferences.pop(key, None)
            assignments.append("dashboard_preferences = ?")
            values.append(json.dumps(merged_preferences, sort_keys=True))
        if not assignments:
            return current
        assignments.append("updated_at = CURRENT_TIMESTAMP")
        values.append(account_id)
        async with self._connect() as db:
            await db.execute(
                f"UPDATE accounts SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
            await db.commit()
        return await self.get_account(account_id)

    async def update_account_tokens(
        self,
        account_id: int,
        *,
        api_token: str | None,
        api_token_expiry: float | None,
        refresh_token: str | None,
        status: str = "active",
    ) -> None:
        await self.init()
        async with self._connect() as db:
            await db.execute(
                """
                UPDATE accounts
                SET api_token = ?, api_token_expiry = ?, refresh_token = ?, status = ?,
                    updated_at = CURRENT_TIMESTAMP, last_validated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (api_token, api_token_expiry, refresh_token, status, account_id),
            )
            await db.commit()

    async def update_account_status(self, account_id: int, status: str) -> None:
        await self.init()
        async with self._connect() as db:
            await db.execute(
                "UPDATE accounts SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, account_id),
            )
            await db.commit()

    async def insert_reading(self, reading: OwletReading, account_id: int) -> list[NotificationEvent]:
        """Store a live reading. Returns the alert events that began with it
        (already committed), so callers can react without re-reading the table."""
        await self.init()
        if not account_id:
            raise ValueError("account_id is required")
        async with self._connect() as db:
            # A late live sample replaces adjacent averaged history atomically.
            minute = reading.recorded_at.replace(second=0, microsecond=0)
            await db.execute(
                "DELETE FROM readings WHERE account_id=? AND device_serial=? AND recorded_at>=? AND recorded_at<? AND json_extract(raw_json, '$.source')=?",
                (account_id, reading.device_serial, (minute-timedelta(minutes=1)).isoformat(),
                 (minute+timedelta(minutes=2)).isoformat(), HISTORY_SOURCE),
            )
            await db.execute(
                """
                INSERT INTO readings (
                    account_id, device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                    movement, sleep_state, skin_temperature, raw_json,
                    battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, device_serial, recorded_at) DO UPDATE SET
                    heart_rate=excluded.heart_rate,
                    oxygen_saturation=excluded.oxygen_saturation,
                    battery=excluded.battery,
                    movement=excluded.movement,
                    sleep_state=excluded.sleep_state,
                    skin_temperature=excluded.skin_temperature,
                    raw_json=excluded.raw_json,
                    battery_minutes=excluded.battery_minutes,
                    movement_bucket=excluded.movement_bucket,
                    oxygen_10_av=excluded.oxygen_10_av,
                    signal_strength=excluded.signal_strength,
                    charging=excluded.charging
                """,
                (
                    account_id,
                    reading.device_serial,
                    reading.recorded_at.isoformat(),
                    reading.heart_rate,
                    reading.oxygen_saturation,
                    reading.battery,
                    reading.movement,
                    reading.sleep_state,
                    reading.skin_temperature,
                    json.dumps(slim_raw(reading.raw), default=str),
                    reading.battery_minutes,
                    reading.movement_bucket,
                    reading.oxygen_10_av,
                    reading.signal_strength,
                    1 if reading.charging else 0,
                ),
            )
            started = await self._insert_notification_rows(db, reading, account_id=account_id)
            await db.commit()
        await self._maybe_update_device_snapshot(reading, account_id)
        return started

    async def _maybe_update_device_snapshot(self, reading: OwletReading, account_id: int) -> None:
        """Keep one full copy of the device payload per sock, re-written only
        when its static portion (firmware, config, MACs...) actually changes."""
        if not reading.raw:
            return
        signature = snapshot_signature(reading.raw)
        if signature == "{}":
            return  # already-slim payload (imports/tests) — nothing static to keep
        cache_key = (account_id, reading.device_serial)
        if self._snapshot_signatures.get(cache_key) == signature:
            return
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT signature FROM device_snapshots WHERE account_id = ? AND device_serial = ?",
                (account_id, reading.device_serial),
            )
            row = await cursor.fetchone()
            if not row or row[0] != signature:
                await db.execute(
                    """
                    INSERT INTO device_snapshots (account_id, device_serial, signature, payload_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(account_id, device_serial) DO UPDATE SET
                        signature=excluded.signature,
                        payload_json=excluded.payload_json,
                        updated_at=CURRENT_TIMESTAMP
                    """,
                    (account_id, reading.device_serial, signature,
                     json.dumps(reading.raw, default=str)),
                )
                await db.commit()
        self._snapshot_signatures[cache_key] = signature

    async def get_device_snapshot(
        self, account_ids: list[int] | None = None, device_serial: str | None = None
    ) -> dict[str, Any] | None:
        await self.init()
        if account_ids is not None and not account_ids:
            return None
        where: list[str] = []
        params: list[Any] = []
        if account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        if device_serial:
            where.append("device_serial = ?")
            params.append(device_serial)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT account_id, device_serial, payload_json, created_at, updated_at
                FROM device_snapshots {clause}
                ORDER BY updated_at DESC LIMIT 1
                """,
                params,
            )
            row = await cursor.fetchone()
        if not row:
            return None
        return {
            "account_id": int(row[0]),
            "device_serial": row[1],
            "payload": json.loads(row[2]) if row[2] else {},
            "created_at": row[3],
            "updated_at": row[4],
        }

    async def _latest_timestamp(
        self,
        device_serial: str | None = None,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> str | None:
        await self.init()
        if account_ids is not None and not account_ids:
            return None
        where_parts: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            where_parts.append("account_id = ?")
            params.append(account_id)
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where_parts.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        if device_serial:
            where_parts.append("device_serial = ?")
            params.append(device_serial)
        where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        async with self._connect() as db:
            cursor = await db.execute(f"SELECT MAX(recorded_at) FROM readings {where}", params)
            row = await cursor.fetchone()
            return row[0] if row and row[0] else None

    async def live_reading_minutes(
        self, account_id: int, device_serial: str, start: datetime, end: datetime
    ) -> list[int]:
        """Minute-aligned epochs (ascending) of the minutes holding a live reading in
        [start, end]. Bucketed in SQL so a 5 s collector returns one row per minute."""
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT DISTINCT substr(recorded_at, 1, 16) AS minute FROM readings
                WHERE account_id = ? AND device_serial = ?
                  AND recorded_at >= ? AND recorded_at <= ?
                  AND json_extract(raw_json, '$.source') IS NOT ?
                ORDER BY minute
                """,
                (account_id, device_serial, start.isoformat(), end.isoformat(), HISTORY_SOURCE),
            )
            rows = await cursor.fetchall()
        # recorded_at is ISO UTC; its first 16 characters are the minute
        return [
            int(datetime.fromisoformat(row[0] + ":00+00:00").timestamp()) for row in rows
        ]

    async def upsert_history_minutes(
        self, account_id: int, device_serial: str, minutes: Iterable[Any], *, profile_id: str | None = None
    ) -> int:
        """Upsert backfilled minutes (app.owlet_history.HistoryMinute); returns rows written.
        A live reading at the same timestamp is never overwritten."""
        await self.init()
        if not minutes:
            return 0
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if profile_id is not None:
                cursor = await db.execute("SELECT dashboard_preferences, status FROM accounts WHERE id = ?", (account_id,))
                row = await cursor.fetchone()
                prefs = json.loads(row[0]) if row else {}
                if (not row or row[1] != "active" or prefs.get("history_backfill_enabled", True) is False
                        or prefs.get("owlet_profile_id") != profile_id):
                    raise ValueError("Backfill settings changed before import")
            cursor = await db.executemany(
                """
                INSERT INTO readings (
                    account_id, device_serial, recorded_at, heart_rate, oxygen_saturation,
                    movement, sleep_state, raw_json
                ) SELECT ?, ?, ?, ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM readings live
                    WHERE live.account_id = ? AND live.device_serial = ?
                      AND live.recorded_at >= ? AND live.recorded_at < ?
                      AND json_extract(live.raw_json, '$.source') IS NOT ?
                )
                ON CONFLICT(account_id, device_serial, recorded_at) DO UPDATE SET
                    heart_rate=excluded.heart_rate,
                    oxygen_saturation=excluded.oxygen_saturation,
                    movement=excluded.movement,
                    sleep_state=excluded.sleep_state,
                    raw_json=excluded.raw_json
                WHERE json_extract(readings.raw_json, '$.source') IS ?
                """,
                [
                    (
                        account_id,
                        device_serial,
                        minute.recorded_at.isoformat(),
                        minute.heart_rate,
                        minute.oxygen_saturation,
                        minute.movement,
                        minute.sleep_state,
                        json.dumps(minute.raw),
                        account_id, device_serial,
                        (minute.recorded_at - timedelta(minutes=1)).isoformat(),
                        (minute.recorded_at + timedelta(minutes=2)).isoformat(),
                        HISTORY_SOURCE, HISTORY_SOURCE,
                    )
                    for minute in minutes
                ],
            )
            await db.commit()
            return cursor.rowcount

    async def history_backfill_state(self, account_id: int) -> dict[str, Any] | None:
        """When the account's history backfill last completed, or None if it never has.
        Kept in dashboard_preferences, which the UI's patches merge into, never replace."""
        account = await self.get_account(account_id)
        state = (account.get("dashboard_preferences") or {}).get("history_backfill")
        return state if isinstance(state, dict) else None

    async def set_history_backfill_state(
        self, account_id: int, state: dict[str, Any] | None
    ) -> None:
        await self.update_account_preferences(
            account_id, dashboard_preferences={"history_backfill": state}
        )

    async def delete_history_minutes(self, account_id: int | None = None) -> int:
        await self.init()
        where = "json_extract(raw_json, '$.source') IS ?"
        params: list[Any] = [HISTORY_SOURCE]
        if account_id is not None:
            where += " AND account_id = ?"
            params.append(account_id)
        async with self._connect() as db:
            cursor = await db.execute(f"DELETE FROM readings WHERE {where}", params)
            await db.commit()
            return cursor.rowcount

    async def latest_live_device_serial(self, account_id: int) -> str | None:
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT device_serial FROM readings
                WHERE account_id = ? AND json_extract(raw_json, '$.source') IS NOT ?
                ORDER BY recorded_at DESC LIMIT 1
                """,
                (account_id, HISTORY_SOURCE),
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def mini_snapshot(
        self, account_id: int, device_serial: str | None
    ) -> tuple[OwletReading | None, dict[str, Any] | None]:
        """Fetch one live sample and one existing notification, not a history rollup."""
        await self.init()
        device_filter = " AND device_serial = ?" if device_serial else ""
        params = (account_id, device_serial) if device_serial else (account_id,)
        # Never scan a large historical-only database looking for live vitals.
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                       movement, sleep_state, skin_temperature, raw_json,
                       battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging
                FROM readings
                WHERE account_id = ?{device_filter} AND recorded_at >= ?
                  AND json_extract(raw_json, '$.source') IS NOT ?
                ORDER BY recorded_at DESC LIMIT 1
                """,
                (*params, cutoff, HISTORY_SOURCE),
            )
            row = await cursor.fetchone()
            if row is None:
                return None, None
            cursor = await db.execute(
                """
                SELECT recorded_at, severity, title, id, event_type, message, read_at
                FROM notifications WHERE account_id = ? AND device_serial = ?
                ORDER BY recorded_at DESC, id DESC LIMIT 1
                """,
                (account_id, row[0]),
            )
            notice = await cursor.fetchone()
        return self._row_to_reading(row), (
            dict(zip(("recorded_at", "severity", "title", "id", "event_type", "message", "read_at"), notice))
            if notice else None
        )

    async def get_readings(
        self,
        hours: int | None = 24,
        limit: int = 5000,
        device_serial: str | None = None,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> list[OwletReading]:
        await self.init()
        if account_ids is not None and not account_ids:
            return []
        latest = await self._latest_timestamp(
            device_serial=device_serial, account_id=account_id, account_ids=account_ids
        )
        where_parts: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            where_parts.append("account_id = ?")
            params.append(account_id)
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where_parts.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        if device_serial:
            where_parts.append("device_serial = ?")
            params.append(device_serial)
        if latest and hours is not None:
            latest_dt = datetime.fromisoformat(latest)
            cutoff = latest_dt - timedelta(hours=int(hours))
            where_parts.append("recorded_at >= ?")
            params.append(cutoff.isoformat())
        where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        params.append(limit)

        async with self._connect() as db:
            # DESC + reverse: when the window holds more rows than the limit,
            # the NEWEST must survive — an ASC limit silently drops today.
            cursor = await db.execute(
                f"""
                SELECT device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                       movement, sleep_state, skin_temperature, raw_json,
                       battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging
                FROM readings
                {where}
                ORDER BY recorded_at DESC
                LIMIT ?
                """,
                params,
            )
            rows = await cursor.fetchall()

        return [self._row_to_reading(row) for row in reversed(rows)]

    async def get_readings_window(
        self,
        *,
        start: datetime,
        end: datetime,
        limit: int = 20000,
        account_ids: list[int] | None = None,
    ) -> list[OwletReading]:
        """Readings inside [start, end) — the fast path for the focus modal."""
        await self.init()
        if account_ids is not None and not account_ids:
            return []
        where_parts = ["recorded_at >= ?", "recorded_at < ?"]
        params: list[Any] = [start.isoformat(), end.isoformat()]
        if account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where_parts.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                       movement, sleep_state, skin_temperature, raw_json,
                       battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging
                FROM readings
                WHERE {' AND '.join(where_parts)}
                ORDER BY recorded_at ASC
                LIMIT ?
                """,
                [*params, limit],
            )
            rows = await cursor.fetchall()
        return [self._row_to_reading(row) for row in rows]

    async def get_analysis_readings(
        self,
        hours: int | None = 24,
        limit: int = 100_000,
        device_serial: str | None = None,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[OwletReading]:
        """Return readings for summaries without materializing large raw payloads."""

        await self.init()
        if account_ids is not None and not account_ids:
            return []
        if hours is not None and start is None:
            latest = await self._latest_timestamp(
                device_serial=device_serial, account_id=account_id, account_ids=account_ids
            )
            if latest:
                start = datetime.fromisoformat(latest) - timedelta(hours=hours)
        where_parts: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            where_parts.append("account_id = ?")
            params.append(account_id)
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where_parts.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        if device_serial:
            where_parts.append("device_serial = ?")
            params.append(device_serial)
        if start is not None:
            where_parts.append("recorded_at >= ?")
            params.append(start.isoformat())
        if end is not None:
            where_parts.append("recorded_at < ?")
            params.append(end.isoformat())
        where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        params.append(limit)

        async with self._connect() as db:
            # DESC + reverse: when the window holds more rows than the limit,
            # the NEWEST must survive — an ASC limit silently drops today, which
            # zeroed every rollup-driven widget on gapless 5s-cadence instances.
            cursor = await db.execute(
                f"""
                SELECT {_ANALYSIS_COLUMNS}
                FROM readings
                {where}
                ORDER BY recorded_at DESC
                LIMIT ?
                """,
                params,
            )
            rows = await cursor.fetchall()

        return [self._row_to_analysis_reading(row) for row in reversed(rows)]

    async def iter_analysis_readings(
        self,
        *,
        account_ids: list[int],
        hours: int | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        device_serial: str | None = None,
        batch_size: int = 5000,
    ) -> AsyncIterator[list[OwletReading]]:
        """Every reading in [start, end), oldest first, in batches — for exports
        too large to hold in memory. `hours` counts back from the newest
        reading, as in get_analysis_readings.

        Each batch is its own short query that resumes after the last row seen
        (keyset pagination on recorded_at, id), so a slow download never keeps a
        read transaction open while the poller is writing. The query takes the
        next rows of each account straight off the (account_id, recorded_at)
        index and merges those, so a batch costs the same at the start of a
        long history as at the end, however many accounts are involved.
        """
        await self.init()
        if not account_ids:
            return
        if hours is not None and start is None:
            latest = await self._latest_timestamp(device_serial=device_serial, account_ids=account_ids)
            if latest:
                start = datetime.fromisoformat(latest) - timedelta(hours=hours)
        where_parts = ["account_id = ?"]
        filters: list[Any] = []
        if device_serial:
            where_parts.append("device_serial = ?")
            filters.append(device_serial)
        if start is not None:
            where_parts.append("recorded_at >= ?")
            filters.append(start.isoformat())
        if end is not None:
            where_parts.append("recorded_at < ?")
            filters.append(end.isoformat())
        where = " AND ".join(where_parts)
        after: tuple[str, int] | None = None
        while True:
            resume = " AND (recorded_at, id) > (?, ?)" if after else ""
            per_account = f"""
                SELECT * FROM (
                    SELECT {_ANALYSIS_COLUMNS}, id AS reading_id, recorded_at AS at
                    FROM readings
                    WHERE {where}{resume}
                    ORDER BY recorded_at, id
                    LIMIT ?
                )"""
            params: list[Any] = []
            for account_id in account_ids:
                params.extend([account_id, *filters, *(after or ()), batch_size])
            async with self._connect() as db:
                cursor = await db.execute(
                    " UNION ALL ".join(per_account for _ in account_ids) + " ORDER BY at, reading_id LIMIT ?",
                    [*params, batch_size],
                )
                rows = await cursor.fetchall()
            if not rows:
                return
            yield [self._row_to_analysis_reading(row) for row in rows]
            if len(rows) < batch_size:
                return
            after = (rows[-1][-1], rows[-1][-2])

    async def get_summary(
        self,
        hours: int | None = 24,
        device_serial: str | None = None,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        readings = await self.get_analysis_readings(
            hours=hours, device_serial=device_serial, account_id=account_id, account_ids=account_ids
        )
        analysis_readings = await self.exclude_challenge_readings(
            readings, account_id=account_id, account_ids=account_ids
        )
        valid_readings = [reading for reading in analysis_readings if not is_offline_reading(reading)]
        first_recorded_at = readings[0].recorded_at.isoformat() if readings else None
        last_recorded_at = readings[-1].recorded_at.isoformat() if readings else None
        return {
            "hours": hours,
            "window": "all" if hours is None else f"{hours}h",
            "device_serial": device_serial,
            "account_id": account_id,
            "count": len(analysis_readings),
            "total_count": len(readings),
            "valid_count": len(valid_readings),
            "offline_count": len(analysis_readings) - len(valid_readings),
            "challenge_count": len(readings) - len(analysis_readings),
            "first_recorded_at": first_recorded_at,
            "last_recorded_at": last_recorded_at,
            "heart_rate": _metric_summary([r.heart_rate for r in valid_readings]),
            "oxygen_saturation": _metric_summary([r.oxygen_saturation for r in valid_readings]),
            "battery": _metric_summary([r.battery for r in readings]),
            "movement": _metric_summary([r.movement for r in valid_readings]),
            "skin_temperature": _metric_summary([
                r.skin_temperature if r.skin_temperature is not None and r.skin_temperature > 0 else None
                for r in valid_readings
            ]),
        }

    async def list_devices(
        self,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        await self.init()
        if account_ids is not None and not account_ids:
            return []
        where = ""
        params: list[Any] = []
        if account_id is not None:
            where = "WHERE r.account_id = ?"
            params = [account_id]
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where = f"WHERE r.account_id IN ({placeholders})"
            params = list(account_ids)
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT r.account_id, r.device_serial, COUNT(*) AS reading_count,
                       MIN(r.recorded_at), MAX(r.recorded_at), a.display_name, a.email
                FROM readings r
                JOIN accounts a ON a.id = r.account_id
                {where}
                GROUP BY r.account_id, r.device_serial
                ORDER BY MAX(r.recorded_at) DESC
                """,
                params,
            )
            rows = await cursor.fetchall()
        return [
            {
                "account_id": int(row[0]),
                "serial": row[1],
                "name": _device_display_name(row[1]),
                "baby_name": _device_baby_name(row[1]),
                "account_name": row[5],
                "account_email": row[6],
                "reading_count": int(row[2] or 0),
                "first_recorded_at": row[3],
                "last_recorded_at": row[4],
            }
            for row in rows
        ]

    async def create_oxygen_challenge(
        self,
        start_time: str | datetime,
        end_time: str | datetime | None = None,
        label: str = "Oxygen challenge",
        notes: str = "",
        account_id: int | None = None,
    ) -> dict[str, Any]:
        await self.init()
        if not account_id:
            raise ValueError("account_id is required")
        start = challenge_time(start_time)
        end = challenge_time(end_time) if end_time else None
        async with self._connect() as db:
            cursor = await db.execute(
                """
                INSERT INTO oxygen_challenges (account_id, start_time, end_time, label, notes, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (account_id, start, end, label or "Oxygen challenge", notes or ""),
            )
            await db.commit()
            challenge_id = int(cursor.lastrowid)
        return await self.get_oxygen_challenge(challenge_id)

    async def update_oxygen_challenge(
        self,
        challenge_id: int,
        *,
        start_time: str | datetime | None = None,
        end_time: str | datetime | None = None,
        label: str | None = None,
        notes: str | None = None,
        clear_end_time: bool = False,
    ) -> dict[str, Any]:
        await self.init()
        current = await self._get_oxygen_challenge_row(challenge_id)
        if not current:
            raise KeyError(challenge_id)
        start = challenge_time(start_time) if start_time else current[2]
        end = None if clear_end_time else (challenge_time(end_time) if end_time else current[3])
        async with self._connect() as db:
            await db.execute(
                """
                UPDATE oxygen_challenges
                SET start_time = ?, end_time = ?, label = ?, notes = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    start,
                    end,
                    label if label is not None else current[4],
                    notes if notes is not None else current[5],
                    challenge_id,
                ),
            )
            await db.commit()
        return await self.get_oxygen_challenge(challenge_id)

    async def delete_oxygen_challenge(
        self,
        challenge_id: int,
        account_ids: list[int] | None = None,
    ) -> int:
        await self.init()
        where = "WHERE id = ?"
        params: list[Any] = [challenge_id]
        if account_ids is not None:
            if not account_ids:
                return 0
            placeholders = ",".join("?" for _ in account_ids)
            where += f" AND account_id IN ({placeholders})"
            params.extend(account_ids)
        async with self._connect() as db:
            cursor = await db.execute(f"DELETE FROM oxygen_challenges {where}", params)
            await db.commit()
            return cursor.rowcount or 0

    async def insert_custom_notification(
        self,
        *,
        account_id: int,
        device_serial: str,
        recorded_at,
        event_type: str,
        severity: str,
        title: str,
        message: str,
        heart_rate: float | None = None,
        oxygen_saturation: float | None = None,
    ) -> None:
        await self.init()
        moment = recorded_at.isoformat() if hasattr(recorded_at, "isoformat") else str(recorded_at)
        async with self._connect() as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO notifications (
                    account_id, device_serial, recorded_at, event_type, severity,
                    title, message, heart_rate, oxygen_saturation, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                """,
                (account_id, device_serial, moment, event_type, severity, title, message,
                 heart_rate, oxygen_saturation),
            )
            await db.commit()

    async def create_care_event(
        self,
        *,
        account_id: int,
        at: str | datetime,
        kind: str,
        note: str = "",
        method: str = "",
        amount_ml: float | None = None,
        duration_min: float | None = None,
    ) -> dict[str, Any]:
        await self.init()
        moment = parse_time(at)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        async with self._connect() as db:
            cursor = await db.execute(
                """INSERT INTO care_events (account_id, at, kind, note, method, amount_ml, duration_min)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (account_id, moment.astimezone(timezone.utc).isoformat(), kind, note or "",
                 method or "", amount_ml, duration_min),
            )
            await db.commit()
            event_id = int(cursor.lastrowid)
            cursor = await db.execute(
                """SELECT id, account_id, at, kind, note, created_at, method, amount_ml, duration_min
                   FROM care_events WHERE id = ?""",
                (event_id,),
            )
            row = await cursor.fetchone()
        return self._row_to_care_event(row)

    async def get_care_events(
        self,
        hours: int | None = 24,
        limit: int = 500,
        account_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        await self.init()
        if account_ids is not None and not account_ids:
            return []
        where: list[str] = []
        params: list[Any] = []
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=int(hours))).isoformat()
            where.append("at >= ?")
            params.append(cutoff)
        if account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        params.append(int(limit))
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT id, account_id, at, kind, note, created_at, method, amount_ml, duration_min
                FROM care_events
                {clause} ORDER BY at DESC LIMIT ?
                """,
                params,
            )
            rows = await cursor.fetchall()
        return [self._row_to_care_event(row) for row in rows]

    async def delete_care_event(
        self,
        event_id: int,
        account_ids: list[int] | None = None,
    ) -> int:
        await self.init()
        where = "WHERE id = ?"
        params: list[Any] = [event_id]
        if account_ids is not None:
            if not account_ids:
                return 0
            placeholders = ",".join("?" for _ in account_ids)
            where += f" AND account_id IN ({placeholders})"
            params.extend(account_ids)
        async with self._connect() as db:
            cursor = await db.execute(f"DELETE FROM care_events {where}", params)
            await db.commit()
            return cursor.rowcount or 0

    def _row_to_care_event(self, row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "id": int(row[0]),
            "account_id": int(row[1]),
            "at": row[2],
            "kind": row[3],
            "note": row[4],
            "created_at": row[5],
            "method": row[6] if len(row) > 6 else "",
            "amount_ml": row[7] if len(row) > 7 else None,
            "duration_min": row[8] if len(row) > 8 else None,
        }

    async def get_oxygen_challenges(
        self,
        hours: int | None = 24,
        limit: int = 100,
        offset: int = 0,
        device_serial: str | None = None,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        await self.init()
        if account_ids is not None and not account_ids:
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        rows, total = await self._oxygen_challenge_rows(
            hours=hours, limit=limit, offset=offset, account_id=account_id, account_ids=account_ids
        )
        if not rows:
            return {"items": [], "total": total, "limit": limit, "offset": offset}
        analysis_hours = None if hours is None else min(24 * 365, max(int(hours) * 2, int(hours) + 24))
        readings = await self.get_analysis_readings(
            hours=analysis_hours,
            limit=100_000,
            device_serial=device_serial,
            account_id=account_id,
            account_ids=account_ids,
        )
        latest = readings[-1].recorded_at if readings else None
        items = [challenge_analysis(self._row_to_challenge(row), readings, latest) for row in rows]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    async def get_oxygen_challenge(
        self,
        challenge_id: int,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        await self.init()
        row = await self._get_oxygen_challenge_row(
            challenge_id, account_id=account_id, account_ids=account_ids
        )
        if not row:
            raise KeyError(challenge_id)
        challenge_account_id = int(row[1])
        readings = await self.get_readings(hours=None, limit=100_000, account_id=challenge_account_id)
        latest = readings[-1].recorded_at if readings else None
        payload = challenge_analysis(self._row_to_challenge(row), readings, latest)
        start = parse_time(payload["start_time"])
        end = parse_time(payload["effective_end_time"])
        duration = end - start
        prior_start = start - duration
        payload["readings"] = [
            reading.model_dump(mode="json", exclude={"raw"})
            for reading in readings
            if start <= reading.recorded_at <= end
        ]
        payload["prior_readings"] = [
            reading.model_dump(mode="json", exclude={"raw"})
            for reading in readings
            if prior_start <= reading.recorded_at <= start
        ]
        return payload

    async def exclude_challenge_readings(
        self,
        readings: list[OwletReading],
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> list[OwletReading]:
        intervals = await self.get_oxygen_challenge_intervals(
            account_id=account_id, account_ids=account_ids
        )
        if not intervals:
            return readings
        return [reading for reading in readings if not reading_in_any_period(reading, intervals)]

    async def get_oxygen_challenge_intervals(
        self,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> list[tuple[datetime, datetime]]:
        await self.init()
        if account_ids is not None and not account_ids:
            return []
        latest = await self._latest_timestamp(account_id=account_id, account_ids=account_ids)
        fallback_end = parse_time(latest) if latest else datetime.now()
        where = ""
        params: list[Any] = []
        if account_id is not None:
            where = "WHERE account_id = ?"
            params = [account_id]
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where = f"WHERE account_id IN ({placeholders})"
            params = list(account_ids)
        async with self._connect() as db:
            cursor = await db.execute(
                f"SELECT start_time, end_time FROM oxygen_challenges {where} ORDER BY start_time ASC",
                params,
            )
            rows = await cursor.fetchall()
        return [(parse_time(row[0]), parse_time(row[1]) if row[1] else fallback_end) for row in rows]

    async def _oxygen_challenge_rows(
        self,
        hours: int | None = 24,
        limit: int = 100,
        offset: int = 0,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> tuple[list[tuple[Any, ...]], int]:
        if account_ids is not None and not account_ids:
            return [], 0
        latest = await self._latest_timestamp(account_id=account_id, account_ids=account_ids)
        where_parts: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            where_parts.append("account_id = ?")
            params.append(account_id)
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where_parts.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        if latest and hours is not None:
            cutoff = parse_time(latest) - timedelta(hours=int(hours))
            where_parts.append("(end_time IS NULL OR end_time >= ?)")
            params.append(cutoff.isoformat())
        where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        async with self._connect() as db:
            count_cursor = await db.execute(f"SELECT COUNT(*) FROM oxygen_challenges {where}", params)
            count_row = await count_cursor.fetchone()
            cursor = await db.execute(
                f"""
                SELECT id, account_id, start_time, end_time, label, notes, created_at, updated_at
                FROM oxygen_challenges
                {where}
                ORDER BY start_time DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            )
            rows = await cursor.fetchall()
        return rows, int(count_row[0] or 0)

    async def _get_oxygen_challenge_row(
        self,
        challenge_id: int,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> tuple[Any, ...] | None:
        if account_ids is not None and not account_ids:
            return None
        where = "WHERE id = ?"
        params: list[Any] = [challenge_id]
        if account_id is not None:
            where += " AND account_id = ?"
            params.append(account_id)
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where += f" AND account_id IN ({placeholders})"
            params.extend(account_ids)
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT id, account_id, start_time, end_time, label, notes, created_at, updated_at
                FROM oxygen_challenges
                {where}
                """,
                params,
            )
            return await cursor.fetchone()

    async def get_notifications(
        self,
        hours: int | None = 24,
        limit: int = 50,
        offset: int = 0,
        device_serial: str | None = None,
        account_id: int | None = None,
        account_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        await self.init()
        if account_ids is not None and not account_ids:
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        latest = await self._latest_timestamp(
            device_serial=device_serial, account_id=account_id, account_ids=account_ids
        )
        where_parts: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            where_parts.append("account_id = ?")
            params.append(account_id)
        elif account_ids is not None:
            placeholders = ",".join("?" for _ in account_ids)
            where_parts.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        if device_serial:
            where_parts.append("device_serial = ?")
            params.append(device_serial)
        if latest and hours is not None:
            latest_dt = datetime.fromisoformat(latest)
            cutoff = latest_dt - timedelta(hours=int(hours))
            where_parts.append("recorded_at >= ?")
            params.append(cutoff.isoformat())
        where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

        async with self._connect() as db:
            count_cursor = await db.execute(f"SELECT COUNT(*) FROM notifications {where}", params)
            count_row = await count_cursor.fetchone()
            total = int(count_row[0] or 0)
            unread_where = f"{where} AND read_at IS NULL" if where else "WHERE read_at IS NULL"
            unread_cursor = await db.execute(
                f"SELECT COUNT(*) FROM notifications {unread_where}", params
            )
            unread_row = await unread_cursor.fetchone()
            unread_total = int(unread_row[0] or 0)
            cursor = await db.execute(
                f"""
                SELECT device_serial, recorded_at, event_type, severity, title, message,
                       heart_rate, oxygen_saturation, battery, sleep_state, details_json,
                       id, read_at
                FROM notifications
                {where}
                ORDER BY recorded_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            )
            rows = await cursor.fetchall()

        items = [
            {
                **self._row_to_notification(row[:11]).model_dump(mode="json"),
                "id": int(row[11]),
                "read_at": row[12],
            }
            for row in rows
        ]
        return {
            "items": items,
            "total": total,
            "unread_total": unread_total,
            "limit": limit,
            "offset": offset,
        }

    async def mark_notifications_read(self, account_ids: list[int] | None = None) -> int:
        await self.init()
        where = "WHERE read_at IS NULL"
        params: list[Any] = []
        if account_ids is not None:
            if not account_ids:
                return 0
            placeholders = ",".join("?" for _ in account_ids)
            where += f" AND account_id IN ({placeholders})"
            params.extend(account_ids)
        async with self._connect() as db:
            cursor = await db.execute(
                f"UPDATE notifications SET read_at = CURRENT_TIMESTAMP {where}", params
            )
            await db.commit()
            return cursor.rowcount or 0

    async def _ensure_notification_backfill(self, db: aiosqlite.Connection) -> None:
        cursor = await db.execute("SELECT value FROM metadata WHERE key = 'notifications_schema_version'")
        row = await cursor.fetchone()
        if row and row[0] == "5":
            return
        await db.execute("DELETE FROM notifications")
        await self._backfill_notifications(db)
        await db.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('notifications_schema_version', '5')"
        )

    async def _backfill_notifications(self, db: aiosqlite.Connection) -> None:
        cursor = await db.execute(
            """
            SELECT account_id, device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                   movement, sleep_state, skin_temperature, raw_json,
                   battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging
            FROM readings
            ORDER BY account_id ASC, device_serial ASC, recorded_at ASC
            """
        )
        rows = await cursor.fetchall()
        active_types_by_key: dict[tuple[int, str], set[str]] = {}
        for row in rows:
            account_id = int(row[0])
            reading = self._row_to_reading(row[1:])
            key = (account_id, reading.device_serial)
            events = extract_notifications(reading)
            current_types = {event.event_type for event in events}
            active_types = active_types_by_key.get(key, set())
            for event in events:
                if event.event_type not in active_types:
                    await self._insert_notification_event(db, event, account_id=account_id)
            active_types_by_key[key] = current_types

    async def _insert_notification_rows(
        self,
        db: aiosqlite.Connection,
        reading: OwletReading,
        *,
        account_id: int,
    ) -> list[NotificationEvent]:
        await self._insert_battery_threshold(db, reading, account_id)
        current_events = extract_notifications(reading)
        if not current_events:
            return []
        previous = await self._previous_reading(db, reading, account_id=account_id)
        # After a long outage nobody knows what happened in between, so a
        # condition that is still (or again) present is announced.
        if previous and reading.recorded_at - previous.recorded_at > ALERT_CONTINUITY_LIMIT:
            previous = None
        previous_types = {event.event_type for event in extract_notifications(previous)} if previous else set()
        started = [event for event in current_events if event.event_type not in previous_types]
        for event in started:
            await self._insert_notification_event(db, event, account_id=account_id)
        return started

    async def monitoring_interruption_active(
        self, account_id: int, device_serial: str, since: str,
    ) -> bool:
        """Check the entire episode; a normal or charging reading ends it."""
        await self.init()
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                       movement, sleep_state, skin_temperature, raw_json,
                       battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging
                FROM readings
                WHERE account_id = ? AND device_serial = ? AND recorded_at >= ?
                ORDER BY recorded_at
                """,
                (account_id, device_serial, since),
            )
            rows = await cursor.fetchall()
        if not rows:
            return False
        for row in rows:
            reading = self._row_to_reading(row)
            if reading.charging or not any(
                event.event_type in {"sock_disconnected", "sock_off"}
                for event in extract_notifications(reading)
            ):
                return False
        return True

    async def _insert_battery_threshold(
        self, db: aiosqlite.Connection, reading: OwletReading, account_id: int,
    ) -> None:
        battery = valid_battery_percent(reading)
        now = datetime.now(timezone.utc)
        stamp = reading.recorded_at
        if (battery is None or battery > BATTERY_THRESHOLD or reading.charging
                or stamp.tzinfo is None or not timedelta(0) <= now - stamp <= timedelta(minutes=2)):
            return
        # Reject out-of-order and backfilled values; notification is for a live crossing.
        cursor = await db.execute(
            """SELECT 1 FROM readings WHERE account_id = ? AND device_serial = ?
               AND recorded_at > ? AND recorded_at <= ?
               AND COALESCE(json_extract(raw_json, '$.source'), '') != ? LIMIT 1""",
            (account_id, reading.device_serial, stamp.isoformat(), now.isoformat(), HISTORY_SOURCE),
        )
        if await cursor.fetchone() is not None:
            return
        # An unknown initial state is not a crossing. Skip invalid packets without
        # rearming; a usable above-threshold observation rearms for this sock only.
        cursor = await db.execute(
            """SELECT device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                      movement, sleep_state, skin_temperature, raw_json, battery_minutes,
                      movement_bucket, oxygen_10_av, signal_strength, charging
               FROM readings WHERE account_id = ? AND device_serial = ?
               AND recorded_at < ? AND recorded_at >= ? AND battery BETWEEN 0 AND 100
               AND COALESCE(json_extract(raw_json, '$.source'), '') != ?
               ORDER BY recorded_at DESC""",
            (account_id, reading.device_serial, stamp.isoformat(),
             (stamp - timedelta(minutes=15)).isoformat(), HISTORY_SOURCE),
        )
        async for row in cursor:
            previous = valid_battery_percent(self._row_to_reading(row))
            if previous is not None:
                if previous > BATTERY_THRESHOLD:
                    await self._insert_notification_event(db, battery_threshold_event(reading), account_id=account_id)
                return

    async def _previous_reading(
        self,
        db: aiosqlite.Connection,
        reading: OwletReading,
        *,
        account_id: int,
    ) -> OwletReading | None:
        cursor = await db.execute(
            """
            SELECT device_serial, recorded_at, heart_rate, oxygen_saturation, battery,
                   movement, sleep_state, skin_temperature, raw_json,
                   battery_minutes, movement_bucket, oxygen_10_av, signal_strength, charging
            FROM readings
            WHERE account_id = ? AND device_serial = ? AND recorded_at < ?
            ORDER BY recorded_at DESC
            LIMIT 1
            """,
            (account_id, reading.device_serial, reading.recorded_at.isoformat()),
        )
        row = await cursor.fetchone()
        return self._row_to_reading(row) if row else None

    async def _insert_notification_event(
        self,
        db: aiosqlite.Connection,
        event: NotificationEvent,
        *,
        account_id: int,
    ) -> None:
        await db.execute(
            """
            INSERT INTO notifications (
                account_id, device_serial, recorded_at, event_type, severity, title, message,
                heart_rate, oxygen_saturation, battery, sleep_state, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, device_serial, recorded_at, event_type) DO UPDATE SET
                severity=excluded.severity,
                title=excluded.title,
                message=excluded.message,
                heart_rate=excluded.heart_rate,
                oxygen_saturation=excluded.oxygen_saturation,
                battery=excluded.battery,
                sleep_state=excluded.sleep_state,
                details_json=excluded.details_json
            """,
            (
                account_id,
                event.device_serial,
                event.recorded_at,
                event.event_type,
                event.severity,
                event.title,
                event.message,
                event.heart_rate,
                event.oxygen_saturation,
                event.battery,
                event.sleep_state,
                json.dumps(event.details, default=str),
            ),
        )

    def _row_to_account(self, row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "id": int(row[0]),
            "email": row[1],
            "region": row[2],
            "display_name": row[3],
            "api_token": row[4],
            "api_token_expiry": row[5],
            "refresh_token": row[6],
            "status": row[7],
            "dashboard_preferences": _sqlite_json_object(row[8]),
            "created_at": row[9],
            "updated_at": row[10],
            "last_validated_at": row[11],
            "user_id": int(row[12]) if len(row) > 12 and row[12] is not None else None,
            "poll_interval_seconds": int(row[13]) if len(row) > 13 and row[13] is not None else None,
            "owlet_password": row[14] if len(row) > 14 else None,
        }

    def _row_to_reading(self, row: tuple[Any, ...]) -> OwletReading:
        raw = json.loads(row[8]) if row[8] else {}
        battery_minutes = row[9] if row[9] is not None else _raw_metric(raw, "battery_minutes", "btt", "BATTERY_MINUTES")
        return OwletReading(
            device_serial=row[0],
            recorded_at=row[1],
            heart_rate=row[2],
            oxygen_saturation=row[3],
            battery=row[4],
            battery_minutes=battery_minutes,
            movement=row[5],
            movement_bucket=row[10],
            oxygen_10_av=row[11],
            signal_strength=row[12],
            charging=bool(row[13]),
            sleep_state=row[6],
            sock_disconnected=raw_flag_active(raw, "sock_disconnected", "SOCK_DISCON_ALRT") or raw_alert_mask_has(raw, 16),
            sock_off=raw_flag_active(raw, "sock_off", "SOCK_OFF") or raw_alert_mask_has(raw, 64),
            skin_temperature=row[7],
            raw=raw,
        )

    def _row_to_analysis_reading(self, row: tuple[Any, ...]) -> OwletReading:
        alerts_mask = _sqlite_float(row[12])
        # model_construct skips validation: these rows were validated on insert,
        # and this path materializes ~100k rows for analytics queries.
        return OwletReading.model_construct(
            device_serial=row[0],
            recorded_at=datetime.fromisoformat(row[1]),
            heart_rate=row[2],
            oxygen_saturation=row[3],
            battery=row[4],
            movement=row[5],
            sleep_state=row[6],
            sock_disconnected=_sqlite_bool(row[8]) or _sqlite_bool(row[9]) or _mask_has(alerts_mask, 16),
            sock_off=_sqlite_bool(row[10]) or _sqlite_bool(row[11]) or _mask_has(alerts_mask, 64),
            skin_temperature=row[7],
            battery_minutes=row[13],
            movement_bucket=row[14],
            oxygen_10_av=row[15],
            signal_strength=row[16],
            charging=bool(row[17]),
            raw={"source": row[18]} if isinstance(row[18], str) and row[18] else {},
        )

    def _row_to_notification(self, row: tuple[Any, ...]) -> NotificationEvent:
        return NotificationEvent(
            device_serial=row[0],
            recorded_at=row[1],
            event_type=row[2],
            severity=row[3],
            title=row[4],
            message=row[5],
            heart_rate=row[6],
            oxygen_saturation=row[7],
            battery=row[8],
            sleep_state=row[9],
            details=json.loads(row[10]) if row[10] else {},
        )

    def _row_to_challenge(self, row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "id": row[0],
            "account_id": row[1],
            "start_time": row[2],
            "end_time": row[3],
            "label": row[4],
            "notes": row[5],
            "created_at": row[6],
            "updated_at": row[7],
        }


def _deep_merge_preferences(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_preferences(dict(merged[key]), value)
        elif value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _sqlite_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if value in (None, ""):
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _sqlite_bool(value: Any) -> bool:
    if value in (None, ""):
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    return str(value).strip().lower() not in {"", "0", "false", "none", "null", "off"}


def _sqlite_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _mask_has(mask: float | None, bit: int) -> bool:
    return mask is not None and bool(int(mask) & bit)


def _metric_summary(values: list[float | None]) -> dict[str, float | str | None]:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return {"min": None, "max": None, "avg": None, "latest": None, "trend": "unknown"}

    avg = sum(clean) / len(clean)
    midpoint = max(1, len(clean) // 2)
    first_avg = sum(clean[:midpoint]) / len(clean[:midpoint])
    second_avg = sum(clean[midpoint:]) / len(clean[midpoint:]) if clean[midpoint:] else first_avg
    delta = second_avg - first_avg
    if abs(delta) < 0.25:
        trend = "flat"
    elif delta > 0:
        trend = "up"
    else:
        trend = "down"

    return {
        "min": min(clean),
        "max": max(clean),
        "avg": round(avg, 2),
        "latest": clean[-1],
        "trend": trend,
    }


def _device_display_name(serial: str | None) -> str:
    if not serial:
        return "Owlet sock"
    return f"Owlet sock {str(serial)[-4:]}"


def _device_baby_name(serial: str | None) -> str:
    # Owlet's raw history rows in this dataset do not carry the child profile name.
    # Keep a short stable label in the UI until a real device/baby name is available.
    return _device_display_name(serial)


def _raw_metric(raw: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = raw.get(key)
        if isinstance(value, dict) and "value" in value:
            value = value.get("value")
        if isinstance(value, dict):
            continue
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


class _WALConnection:
    """Async context manager: aiosqlite connection with WAL + busy timeout."""

    def __init__(self, db_path):
        self._db_path = db_path
        self._db = None

    async def __aenter__(self):
        self._db = await aiosqlite.connect(self._db_path, timeout=15)
        await self._db.execute("PRAGMA busy_timeout = 15000")
        await self._db.execute("PRAGMA journal_mode = WAL")
        await self._db.execute("PRAGMA synchronous = NORMAL")
        return self._db

    async def __aexit__(self, exc_type, exc, tb):
        await self._db.close()
        return False
