from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from app.config import account_timezone
from app.models import OwletReading
from app.owlet_client import OwletClient, OwletPaused
from app.owlet_profiles import sync_profiles
from app.owlet_history import HistoryBackfill
from app.quality import is_offline_reading
from app.store import ReadingStore

logger = logging.getLogger(__name__)

ReadOnce = Callable[[], Awaitable[OwletReading]]
TokenSnapshot = Callable[[], dict[str, Any]]
# (account_id, alert events that just started) -> None; must not block.
EventSink = Callable[[int | None, list[Any]], None]


class HistoryJob(Protocol):
    async def run_once(self) -> int: ...


def _parse_clock(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str) or ":" not in value:
        return None
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
    except ValueError:
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def _day_start_local(now_local: datetime, prefs: dict[str, Any]) -> datetime:
    """The day begins when the night ends (default 7 AM local)."""
    night_end = _parse_clock(prefs.get("night_end")) or (7, 0)
    start = now_local.replace(hour=night_end[0], minute=night_end[1], second=0, microsecond=0)
    if start > now_local:
        start -= timedelta(days=1)
    return start


def _fmt_duration(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def _fmt_clock(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'PM' if moment.hour >= 12 else 'AM'}"


class Poller:
    def __init__(
        self,
        store: ReadingStore,
        read_once: ReadOnce,
        interval_seconds: int = 30,
        account_id: int | None = None,
        token_snapshot: TokenSnapshot | None = None,
        history: HistoryJob | None = None,
        history_interval_seconds: float = 24 * 3600,
        history_initial_delay_seconds: float = 60,
        history_retry_seconds: float = 3600,
        event_sink: EventSink | None = None,
    ):
        self.event_sink = event_sink
        self.store = store
        self.read_once = read_once
        self.interval_seconds = interval_seconds
        self.account_id = account_id
        self.token_snapshot = token_snapshot
        self.history = history
        self.history_interval_seconds = history_interval_seconds
        self.history_initial_delay_seconds = history_initial_delay_seconds
        self.history_retry_seconds = history_retry_seconds
        self._task: asyncio.Task[None] | None = None
        self._history_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._last_alert_o2: float | None = None
        self._last_alert_at = float("-inf")   # monotonic clock starts near 0 on fresh boots
        self._last_readiness_key: str | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="owlet-poller")
        if self.history is not None and (self._history_task is None or self._history_task.done()):
            # separate task, so a slow backfill never delays live polling
            self._history_task = asyncio.create_task(
                self._run_history(), name="owlet-history-backfill"
            )

    async def stop(self, *, drain_timeout: float = 4.0) -> None:
        """Stop collecting. Bounded so it can't hang a request: if the poll loop
        is mid-flight on a slow/flaky Owlet call, cancellation may not land until
        that call returns, so we wait only briefly for a clean unwind and then
        move on. The task is already cancelled and its account disconnected, so
        it does nothing further even if it outlives this await."""
        self._stop.set()
        tasks = [task for task in (self._task, self._history_task) if task]
        for task in tasks:
            task.cancel()
        if tasks:
            done, _pending = await asyncio.wait(tasks, timeout=drain_timeout)
            for task in done:
                if not task.cancelled():
                    task.exception()  # retrieve it, so asyncio doesn't warn at shutdown

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                reading = await self.read_once()
                started = await self.store.insert_reading(reading, account_id=self.account_id)
                self._announce(started)
                await self._check_custom_alert(reading)
                await self._persist_tokens()
                logger.info(
                    "stored owlet reading serial=%s hr=%s spo2=%s",
                    reading.device_serial,
                    reading.heart_rate,
                    reading.oxygen_saturation,
                )
            except asyncio.CancelledError:
                raise
            except OwletPaused as paused:
                # Already logged once when the pause began; stay quiet until it ends.
                logger.debug("Owlet poll skipped: %s", paused)
            except TimeoutError:
                logger.warning("Owlet did not answer in time; will retry")
            except Exception:
                logger.exception("Owlet poll failed; will retry")
            try:
                # The evening readiness report should still fire when the sock
                # is offline — it summarizes the day, not the current reading.
                await self._maybe_send_readiness()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Readiness report failed; will retry")
            await asyncio.sleep(self.interval_seconds)

    def _announce(self, events: Any) -> None:
        """Offer just-stored alert events to the sink (Web Push). The sink only
        queues; whatever it does, a failure here must not cost a poll cycle."""
        if not events or self.event_sink is None:
            return
        try:
            self.event_sink(self.account_id, events)
        except Exception:
            logger.exception("event sink failed")

    async def restart_history(self, enabled: bool) -> None:
        if self._history_task is not None:
            self._history_task.cancel()
            await asyncio.gather(self._history_task, return_exceptions=True)
            self._history_task = None
        if enabled and self.history is not None and not self._stop.is_set():
            self._history_task = asyncio.create_task(self._run_history(), name="owlet-history-backfill")

    async def _run_history(self) -> None:
        """Backfill shortly after start, then on an interval (sooner after a failure)."""
        await asyncio.sleep(self.history_initial_delay_seconds)
        while not self._stop.is_set():
            delay = self.history_interval_seconds
            try:
                await self.history.run_once()  # type: ignore[union-attr]
            except asyncio.CancelledError:
                raise
            except Exception:
                delay = min(delay, self.history_retry_seconds)
                logger.warning("Owlet history backfill failed; retrying in %.0f s", delay)
                await self.store.update_account_preferences(self.account_id, dashboard_preferences={
                    "history_backfill_status": {"state": "failed", "checked_at": datetime.now(timezone.utc).isoformat()}
                })
            await asyncio.sleep(delay)

    async def _check_custom_alert(self, reading: OwletReading) -> None:
        """User-configurable low-O2 alert: crossing below the account's chosen
        threshold writes a critical notification row, which the shell then
        surfaces as a bell item, badge, toast, and system notification."""
        if self.account_id is None:
            return
        if is_offline_reading(reading) or reading.oxygen_saturation is None:
            self._last_alert_o2 = None
            return
        value = float(reading.oxygen_saturation)
        previous = self._last_alert_o2
        self._last_alert_o2 = value
        try:
            account = await self.store.get_account(self.account_id)
        except KeyError:
            return
        prefs = account.get("dashboard_preferences") or {}
        threshold = prefs.get("o2_alert_threshold")
        if not isinstance(threshold, (int, float)) or threshold <= 0:
            return
        crossed = value < threshold and (previous is None or previous >= threshold)
        if not crossed:
            return
        # Until this crossing is on record, keep judging against the value before
        # it: a dip that outlasts the 10-minute limit (or a failed write) still
        # gets its alert, and one that recovers first does not.
        self._last_alert_o2 = previous
        now = asyncio.get_event_loop().time()
        if now - self._last_alert_at < 600:
            return
        await self.store.insert_custom_notification(
            account_id=self.account_id,
            device_serial=reading.device_serial,
            recorded_at=reading.recorded_at,
            event_type="custom_low_oxygen",
            severity="critical",
            title=f"O2 dipped to {value:.0f}%",
            message=f"Below your {int(threshold)}% alert level.",
            heart_rate=reading.heart_rate,
            oxygen_saturation=value,
        )
        self._last_alert_o2 = value
        self._last_alert_at = now

    async def _maybe_send_readiness(self) -> None:
        """Evening prep report: at the user's chosen local time, summarize the
        day so far (awake time, naps, feeds) into an info notification. The
        recorded_at is the scheduled moment itself, so the unique notification
        index dedupes across poll ticks and restarts."""
        if self.account_id is None:
            return
        try:
            account = await self.store.get_account(self.account_id)
        except KeyError:
            return
        prefs = account.get("dashboard_preferences") or {}
        report_time = _parse_clock(prefs.get("readiness_report_time"))
        if report_time is None:
            return
        now_local = datetime.now(account_timezone(prefs))
        fire_local = now_local.replace(
            hour=report_time[0], minute=report_time[1], second=0, microsecond=0
        )
        # Not due yet, or so overdue (collector was down all evening) that a
        # "tonight's prep" ping would land mid-night and just be noise.
        if now_local < fire_local or now_local - fire_local > timedelta(hours=2):
            return
        fire_key = fire_local.astimezone(timezone.utc).isoformat()
        if self._last_readiness_key == fire_key:
            return
        self._last_readiness_key = fire_key
        day_start = _day_start_local(now_local, prefs)
        title, message, device_serial = await self._readiness_summary(day_start, now_local)
        await self.store.insert_custom_notification(
            account_id=self.account_id,
            device_serial=device_serial,
            recorded_at=fire_key,
            event_type="night_readiness",
            severity="info",
            title=title,
            message=message,
        )

    async def _readiness_summary(
        self, day_start: datetime, now_local: datetime
    ) -> tuple[str, str, str]:
        span_hours = max(1, int((now_local - day_start).total_seconds() // 3600) + 2)
        rows = await self.store.get_analysis_readings(
            hours=span_hours, account_ids=[self.account_id]
        )
        rows = [r for r in rows if r.recorded_at >= day_start]
        rows.sort(key=lambda r: r.recorded_at)
        awake_s = sleep_s = 0.0
        naps: list[tuple[datetime, datetime]] = []
        nap_start: datetime | None = None
        nap_end: datetime | None = None
        device_serial = rows[-1].device_serial if rows else "readiness"
        for prev, cur in zip(rows, rows[1:], strict=False):
            duration = min((cur.recorded_at - prev.recorded_at).total_seconds(), 300.0)
            state = None if prev.sleep_state is None else str(prev.sleep_state)
            if state == "1":
                awake_s += duration
            elif state in ("8", "15"):
                sleep_s += duration
            asleep = state in ("8", "15")
            if asleep:
                if nap_end is not None and (prev.recorded_at - nap_end).total_seconds() > 600:
                    if nap_start and (nap_end - nap_start).total_seconds() >= 900:
                        naps.append((nap_start, nap_end))
                    nap_start = None
                if nap_start is None:
                    nap_start = prev.recorded_at
                nap_end = cur.recorded_at
        if nap_start and nap_end and (nap_end - nap_start).total_seconds() >= 900:
            naps.append((nap_start, nap_end))
        feeds = [
            e
            for e in await self.store.get_care_events(
                hours=span_hours, account_ids=[self.account_id]
            )
            if e.get("kind") == "Feeding"
            and datetime.fromisoformat(str(e["at"])) >= day_start
        ]
        tz = now_local.tzinfo
        parts = []
        if naps:
            nap_total = sum((end - start).total_seconds() for start, end in naps)
            last_end = max(end for _, end in naps).astimezone(tz)
            parts.append(
                f"{len(naps)} nap{'s' if len(naps) != 1 else ''} totalling "
                f"{_fmt_duration(nap_total)}, the last ending {_fmt_clock(last_end)}."
            )
        else:
            parts.append("No naps registered today.")
        if feeds:
            last_feed = max(
                datetime.fromisoformat(str(e["at"])) for e in feeds
            ).astimezone(tz)
            total_ml = sum(e.get("amount_ml") or 0 for e in feeds)
            total_nursed = sum(e.get("duration_min") or 0 for e in feeds)
            amounts = []
            if total_ml:
                ounces = round(total_ml / 29.5735 * 2) / 2
                amounts.append(f"{ounces:g} oz")
            if total_nursed:
                amounts.append(f"{round(total_nursed)}m nursed")
            amount_text = f" ({', '.join(amounts)})" if amounts else ""
            parts.append(
                f"{len(feeds)} feed{'s' if len(feeds) != 1 else ''}{amount_text} logged, "
                f"last at {_fmt_clock(last_feed)}."
            )
        title = f"Tonight's prep — {_fmt_duration(awake_s)} awake today"
        return title, " ".join(parts), device_serial

    async def _persist_tokens(self) -> None:
        if self.account_id is None or self.token_snapshot is None:
            return
        tokens = self.token_snapshot()
        await self.store.update_account_tokens(
            self.account_id,
            api_token=tokens.get("api_token"),
            api_token_expiry=tokens.get("expiry"),
            refresh_token=tokens.get("refresh"),
            status="active",
        )


def history_for_client(
    store: ReadingStore, account_id: int, region: str, client: OwletClient, days: int
) -> HistoryBackfill | None:
    """The account's history job, or None when backfill is off. The token and serial are
    read lazily because both can change after start."""
    if days <= 0:
        return None
    return HistoryBackfill(
        store,
        account_id,
        region,
        refresh_token=lambda: client.tokens.get("refresh"),
        device_serial=lambda: client.sock.serial if client.sock else None,
        initial_days=days,
    )


async def create_account_poller(
    store: ReadingStore,
    account: dict[str, Any],
    interval_seconds: int,
    *,
    password: str | None = None,
    history_days: int = 0,
    history_interval_seconds: float = 24 * 3600,
    event_sink: EventSink | None = None,
) -> tuple[Poller, OwletClient]:
    client = OwletClient(
        email=account.get("email") or None,
        password=password,
        region=str(account.get("region") or "world"),
        api_token=account.get("api_token"),
        api_token_expiry=account.get("api_token_expiry"),
        refresh_token=account.get("refresh_token"),
    )
    await client.connect()
    client.discard_password()
    await store.update_account_tokens(
        int(account["id"]),
        api_token=client.tokens.get("api_token"),
        api_token_expiry=client.tokens.get("expiry"),
        refresh_token=client.tokens.get("refresh"),
        status="active",
    )
    await sync_profiles(store, int(account["id"]), client)
    poller = Poller(
        store=store,
        read_once=client.read_once,
        interval_seconds=interval_seconds,
        account_id=int(account["id"]),
        token_snapshot=lambda: client.tokens,
        history=history_for_client(store, int(account["id"]), client.region, client, history_days),
        history_interval_seconds=history_interval_seconds,
        event_sink=event_sink,
    )
    return poller, client


async def create_owlet_poller(
    store: ReadingStore,
    email: str,
    password: str,
    region: str,
    interval_seconds: int,
    account_id: int,
    *,
    history_days: int = 0,
    history_interval_seconds: float = 24 * 3600,
    event_sink: EventSink | None = None,
) -> tuple[Poller, OwletClient]:
    account = {
        "id": account_id,
        "email": email,
        "region": region,
        "api_token": None,
        "api_token_expiry": None,
        "refresh_token": None,
    }
    return await create_account_poller(
        store,
        account,
        interval_seconds,
        password=password,
        history_days=history_days,
        history_interval_seconds=history_interval_seconds,
        event_sink=event_sink,
    )
