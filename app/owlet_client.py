from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from pyowletapi.api import OwletAPI
from pyowletapi.const import PROPERTIES, VITALS_2, VITALS_3
from pyowletapi.exceptions import OwletDevicesError
from pyowletapi.sock import Sock

from app.models import OwletReading, normalize_reading

logger = logging.getLogger(__name__)

# pyowletapi sets no timeout, so a hung connection would stall polling for
# aiohttp's default five minutes. Give up and let the next poll try again.
REQUEST_TIMEOUT_SECONDS = 20.0
# When Owlet rate limits or fails, stop calling it for a while: a Retry-After
# header sets the pause, otherwise it doubles from MIN_BACKOFF to MAX_BACKOFF.
BACKOFF_STATUSES = frozenset({429, 500, 502, 503, 504})
MIN_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 900.0


class OwletPaused(Exception):
    """Owlet asked us to slow down; nothing is wrong with the account."""

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


class OwletClient:
    """Small adapter around pyowletapi so the rest of the app stays testable."""

    def __init__(
        self,
        email: str | None = None,
        password: str | None = None,
        region: str = "world",
        *,
        api_token: str | None = None,
        api_token_expiry: float | None = None,
        refresh_token: str | None = None,
    ):
        self.email = email
        self.password = password
        self.region = region
        self._throttled: tuple[int, str | None] | None = None
        self._backoff = 0.0
        self._paused_until = 0.0
        self._clock = time.monotonic
        trace = aiohttp.TraceConfig()
        trace.on_request_end.append(self._note_response)
        self.api = OwletAPI(
            region,
            user=email,
            password=password,
            token=api_token,
            expiry=api_token_expiry,
            refresh=refresh_token,
            session=aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
                trace_configs=[trace],
            ),
        )
        self.sock: Sock | None = None

    @property
    def tokens(self) -> dict[str, Any]:
        return dict(self.api.tokens)

    def discard_password(self) -> None:
        self.password = None
        if hasattr(self.api, "_password"):
            self.api._password = None  # noqa: SLF001 - pyowletapi has no public password-clear hook.

    async def connect(self) -> None:
        await self.api.authenticate()
        devices_response = await self.api.get_devices()
        devices = _unwrap_devices(devices_response)
        if not devices:
            raise OwletDevicesError("No Owlet devices found for this account")

        # Prefer Smart Sock / Dream Sock v3 devices, but fall back to first device.
        chosen = devices[0]
        for candidate in devices:
            device = candidate.get("device", candidate)
            model = str(device.get("oem_model") or device.get("model") or "").lower()
            if "ss3" in model or "sock" in model:
                chosen = candidate
                break

        device_data = chosen.get("device", chosen)
        self.sock = _TolerantSock(self.api, device_data)
        logger.info("Connected to Owlet device serial=%s", self.sock.serial)

    async def profiles(self) -> list[dict]:
        from app.owlet_profiles import fetch_profiles
        return await fetch_profiles(
            self.region, self.tokens.get("refresh") or "",
            device_serial=self.sock.serial if self.sock else None,
        )

    async def read_once(self) -> OwletReading:
        wait = self._paused_until - self._clock()
        if wait > 0:
            raise OwletPaused(f"Waiting {wait:.0f}s before calling Owlet again", wait)
        self._throttled = None
        try:
            if self.sock is None:
                await self.connect()
            assert self.sock is not None
            response: dict[str, Any] = await self.sock.update_properties()
        except Exception as err:
            if self._throttled is None:
                raise
            # pyowletapi reports any refused request as a generic connection
            # (or even sign-in) error. The status says what really happened.
            raise self._pause(*self._throttled) from err
        if self._backoff:
            logger.info("Owlet is answering again; polling resumes")
            self._backoff = 0.0
        properties = response.get("properties") or {}
        raw_properties = response.get("raw_properties") or {}
        merged = {**raw_properties, **properties}
        return normalize_reading(merged, device_serial=self.sock.serial)

    async def _note_response(self, _session: Any, _context: Any, params: Any) -> None:
        if params.response.status in BACKOFF_STATUSES:
            self._throttled = (params.response.status, params.response.headers.get("Retry-After"))

    def _pause(self, status: int, retry_after: str | None) -> OwletPaused:
        wait = _retry_after_seconds(retry_after)
        if wait is None:
            self._backoff = min(max(self._backoff * 2, MIN_BACKOFF_SECONDS), MAX_BACKOFF_SECONDS)
            wait = self._backoff
        else:
            # Remember that we are backing off, so recovery is logged.
            self._backoff = max(self._backoff, MIN_BACKOFF_SECONDS)
        wait = min(max(wait, 1.0), MAX_BACKOFF_SECONDS)
        self._paused_until = self._clock() + wait
        logger.warning("Owlet returned status %s; pausing polls for %.0fs", status, wait)
        return OwletPaused(f"Owlet returned status {status}; retrying in {wait:.0f}s", wait)

    async def close(self) -> None:
        await self.api.close()


class _TolerantSock(Sock):
    """A sock whose poll survives one missing or unreadable value.

    pyowletapi converts every value in one pass, so a null movement or a
    "bad" signal strength raises and the whole reading is lost. Here such a
    value is left out of what the library converts and reported as None.
    """

    async def _check_revision(self) -> None:
        try:
            await super()._check_revision()
        except (KeyError, TypeError, ValueError):
            pass  # the hardware revision is informational; try again next poll

    async def _normalise_properties(self):
        raw = self._raw_properties
        cleaned, unreadable = _readable_copy(raw, self._version, self.serial)
        self._raw_properties = cleaned
        try:
            properties = await super()._normalise_properties()
        finally:
            self._raw_properties = raw
        for key in unreadable:
            properties[key] = None
        return properties


def _converts(data_type: type, value: Any) -> bool:
    if value is None:
        return False
    try:
        data_type(value)
    except (TypeError, ValueError):
        return False
    return True


def _readable_copy(raw: dict[str, Any], version: int | None, serial: str) -> tuple[dict[str, Any], list[str]]:
    """Return `raw` without the values pyowletapi cannot convert, and their keys."""
    cleaned = dict(raw)
    unreadable: list[str] = []
    for table in (PROPERTIES, VITALS_2) if version == 2 else (PROPERTIES,):
        for data_type, names in table.items():
            for key, name in names.items():
                if name not in raw:
                    continue
                entry = raw[name]
                if isinstance(entry, dict) and ("value" not in entry or _converts(data_type, entry["value"])):
                    continue
                cleaned.pop(name, None)
                unreadable.append(key)
    if version == 3:
        entry = raw.get("REAL_TIME_VITALS")
        entry = dict(entry) if isinstance(entry, dict) else {}
        try:
            vitals = json.loads(entry["value"])
            if not isinstance(vitals, dict):
                raise ValueError("not an object")
        except (KeyError, TypeError, ValueError):
            logger.warning("Unreadable REAL_TIME_VITALS for %s", serial)
            vitals = {}
        for data_type, names in VITALS_3.items():
            for key, name in names.items():
                if name in vitals and key != "base_station_on" and not _converts(data_type, vitals[name]):
                    del vitals[name]
                    unreadable.append(key)
        entry["value"] = json.dumps(vitals)
        try:
            datetime.strptime(entry["data_updated_at"], "%Y-%m-%dT%H:%M:%SZ")
        except (KeyError, TypeError, ValueError):
            entry.pop("data_updated_at", None)
        cleaned["REAL_TIME_VITALS"] = entry
    if unreadable:
        logger.debug("Unreadable Owlet values for %s: %s", serial, ", ".join(unreadable))
    return cleaned, unreadable


def _retry_after_seconds(value: str | None) -> float | None:
    """A Retry-After header as seconds from now, or None when it is unusable."""
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(value).timestamp() - time.time()
    except (TypeError, ValueError):
        return None


def _unwrap_devices(devices_response: Any) -> list[dict[str, Any]]:
    if isinstance(devices_response, list):
        return devices_response
    if isinstance(devices_response, dict):
        if isinstance(devices_response.get("response"), list):
            return devices_response["response"]
        if isinstance(devices_response.get("devices"), list):
            return devices_response["devices"]
    return []
