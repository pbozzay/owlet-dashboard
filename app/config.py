from __future__ import annotations

from datetime import UTC, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def account_timezone(prefs: dict[str, Any]) -> tzinfo:
    """Use the configured time zone, then the saved device offset, then UTC."""
    name = prefs.get("timezone")
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (KeyError, ValueError, ZoneInfoNotFoundError):
            pass
    offset = prefs.get("tz_offset_minutes")
    if isinstance(offset, (int, float)) and -840 <= offset <= 840:
        return timezone(timedelta(minutes=int(offset)))
    return UTC


class Settings(BaseSettings):
    owlet_email: str | None = Field(default=None, alias="OWLET_EMAIL")
    owlet_password: str | None = Field(default=None, alias="OWLET_PASSWORD")
    owlet_region: str = Field(default="world", alias="OWLET_REGION")
    # Owlet's own app refreshes roughly every 5 seconds; match that by default.
    poll_interval_seconds: int = Field(default=5, alias="POLL_INTERVAL_SECONDS")
    database_path: Path = Field(default=Path("data/owlet.sqlite3"), alias="DATABASE_PATH")
    host: str = Field(default="127.0.0.1", alias="HOST")
    port: int = Field(default=8788, alias="PORT")
    owlet_basic_auth_username: str | None = Field(default=None, alias="OWLET_BASIC_AUTH_USERNAME")
    owlet_basic_auth_password: str | None = Field(default=None, alias="OWLET_BASIC_AUTH_PASSWORD")
    owlet_share_token: str | None = Field(default=None, alias="OWLET_SHARE_TOKEN")
    # Seeds an 'admin'/'password' login at startup. Convenience for local/desktop
    # use only - NEVER enable on a publicly reachable deployment.
    seed_default_admin: bool = Field(default=False, alias="SEED_DEFAULT_ADMIN")
    # Set by the desktop shell: surfaces the collects-only-while-running warning.
    desktop_mode: bool = Field(default=False, alias="OWLET_DESKTOP")
    # Gap backfill from Owlet's history services; see app/owlet_history.py.
    history_backfill: bool = Field(default=True, alias="HISTORY_BACKFILL")
    history_backfill_days: int = Field(default=365, alias="HISTORY_BACKFILL_DAYS")
    history_backfill_interval_hours: float = Field(
        default=24, alias="HISTORY_BACKFILL_INTERVAL_HOURS"
    )

    # Opt-in Web Push for device/technical events; see app/push.py. The contact
    # is the VAPID "sub" claim (mailto: or https: URL) push services require.
    web_push_enabled: bool = Field(default=False, alias="WEB_PUSH_ENABLED")
    web_push_contact: str | None = Field(default=None, alias="WEB_PUSH_CONTACT")
    web_push_vapid_key_file: Path | None = Field(default=None, alias="WEB_PUSH_VAPID_KEY_FILE")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    @property
    def has_owlet_credentials(self) -> bool:
        return bool(self.owlet_email and self.owlet_password)

    @property
    def basic_auth_enabled(self) -> bool:
        return bool(self.owlet_basic_auth_username and self.owlet_basic_auth_password)

    @property
    def share_enabled(self) -> bool:
        return bool(self.owlet_share_token)

    @property
    def vapid_key_path(self) -> Path:
        return self.web_push_vapid_key_file or self.database_path.parent / "vapid_private.pem"

    @property
    def history_days(self) -> int:
        return self.history_backfill_days if self.history_backfill else 0

    @property
    def history_interval_seconds(self) -> float:
        return self.history_backfill_interval_hours * 3600
