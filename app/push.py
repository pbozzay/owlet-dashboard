"""Opt-in Web Push for device events and, per device, oxygen alerts.

Deliberately separate from collection: the poller hands freshly stored events to
``PushService.enqueue`` (synchronous, never blocks, never raises) and a single
worker task does the slow network part. A dead push service, a full queue, or a
bad subscription can therefore never delay or fail a reading write.

Only events in ``PUSH_EVENTS`` are announced, with fixed generic text — no
names, measurements, or serial numbers ever leave the server in a push.

Oxygen alerts (``OXYGEN_EVENTS``) go only to devices whose owner switched them
on for that device. A push is best effort: it can arrive late or not at all
(no connectivity, a Focus mode, the push service itself), so it complements the
Owlet app and Base Station alarms and never replaces them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from app.push_store import PushStore

logger = logging.getLogger(__name__)

PUSH_TITLE = "Owlet Dashboard"
# event_type -> body. Adding an event here is the whole opt-in for pushing it.
PUSH_EVENTS: dict[str, str] = {
    "low_battery": "Sock battery is low. Open the dashboard to check.",
    "critical_battery": "Sock battery is critically low. Open the dashboard to check.",
    "sock_disconnected": "The sock stopped reporting. Open the dashboard to check.",
    "sock_off": "The sock is off. Open the dashboard to check.",
    "lost_power": "The Base Station lost power. Open the dashboard to check.",
    # Owlet's own alert flags, and the dashboard's "Low-O2 alert" level.
    "low_oxygen": "Low oxygen alert. Open the dashboard to check.",
    "critical_oxygen": "Low oxygen alert. Open the dashboard to check.",
    "custom_low_oxygen": "Oxygen went below your alert level. Open the dashboard to check.",
}
# Sent only to devices that opted in to oxygen alerts (off by default).
OXYGEN_EVENTS = frozenset({"low_oxygen", "critical_oxygen", "custom_low_oxygen"})
# event_type -> seconds the condition must last before it is announced. A sock
# that drops its connection for a moment and comes straight back is not news.
CONFIRM_SECONDS: dict[str, float] = {
    "sock_disconnected": 60.0,
    "sock_off": 60.0,   # taking the sock off and docking it is routine, not news
}
# When both start in the same reading, only the more serious one is announced.
SUPERSEDED_BY: dict[str, str] = {"low_battery": "critical_battery", "low_oxygen": "critical_oxygen"}
TEST_BODY = "Test notification. This device is set up to receive alerts."

# Browser push services. Subscriptions are user-supplied URLs the server will
# POST to, so anything else is refused (no SSRF into the local network).
PUSH_HOST_SUFFIXES = (
    "push.apple.com",
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "notify.windows.com",
)

TTL_SECONDS = 300            # an alert is not worth delivering late
MAX_EVENT_AGE_SECONDS = 300  # skip anything that isn't happening now
FUTURE_TOLERANCE_SECONDS = 30
COOLDOWN_SECONDS = 30 * 60   # per account + sock + event
# An oxygen alert is only queued when it starts (and the dashboard's own level
# alert already limits itself), so this just stops a flapping flag from buzzing.
OXYGEN_COOLDOWN_SECONDS = 5 * 60
SEND_TIMEOUT_SECONDS = 10
RETRY_DELAYS = (2.0, 8.0)    # after a temporary failure
QUEUE_SIZE = 100


class PushGone(Exception):
    """The subscription no longer exists or cannot be used with this key."""


class PushRejected(Exception):
    """Permanent failure that is not the subscription's fault (bad VAPID...)."""


class PushTemporaryError(Exception):
    """Worth retrying: timeout, 429, 5xx, network trouble."""


# (account_id, device_serial, event_type) -> is that alert still on right now?
StillActive = Callable[[int, str, str, str], Awaitable[bool]]


class Transport(Protocol):
    async def __call__(
        self, subscription: dict[str, Any], payload: str, *, ttl: int, urgency: str = "normal"
    ) -> None: ...


@dataclass(frozen=True)
class _Job:
    account_id: int
    device_serial: str
    event_type: str
    recorded_at: str
    not_before: float = 0.0  # wall-clock time; 0 = deliver straight away


def is_allowed_endpoint(endpoint: str) -> bool:
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return False
    host = (url.hostname or "").lower()
    if url.scheme != "https" or url.username or url.password or port not in (None, 443):
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in PUSH_HOST_SUFFIXES)


def load_or_create_vapid(key_path: Path):
    """The server's VAPID identity. Generated once and kept next to the
    database (never in Git); rotating it invalidates every subscription."""
    from py_vapid import Vapid

    if key_path.exists():
        return Vapid.from_file(str(key_path))
    vapid = Vapid()
    vapid.generate_keys()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    # Create with 0600 up front; never world-readable, even briefly.
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(vapid.private_pem())
    return vapid


def application_server_key(vapid) -> str:
    """Public key in the form PushManager.subscribe() expects."""
    from cryptography.hazmat.primitives import serialization

    raw = vapid.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_pywebpush_transport(vapid, contact: str) -> Transport:
    async def send(subscription: dict[str, Any], payload: str, *, ttl: int, urgency: str = "normal") -> None:
        from pywebpush import WebPushException, webpush_async

        try:
            await asyncio.wait_for(
                webpush_async(
                    subscription,
                    data=payload,
                    vapid_private_key=vapid,
                    vapid_claims={"sub": contact},  # fresh dict: pywebpush adds aud/exp
                    ttl=ttl,
                    headers={"Urgency": urgency},
                    timeout=SEND_TIMEOUT_SECONDS,
                ),
                timeout=SEND_TIMEOUT_SECONDS + 5,
            )
        except WebPushException as exc:
            status = exc.status_code
            if status in (404, 410):
                raise PushGone() from exc
            if status is None or status == 429 or status >= 500:
                raise PushTemporaryError(f"push service status {status}") from exc
            reason = await _reason(exc)
            if status == 400 and reason == "VapidPkHashMismatch":
                # Apple still has the browser subscription, but it is bound
                # to a previous VAPID key. Force a fresh browser registration.
                raise PushGone() from exc
            # Other signing errors are server-side and must not remove devices.
            suffix = f" ({reason})" if reason else ""
            raise PushRejected(f"push service status {status}{suffix}") from exc
        except Exception as exc:  # timeout, DNS, TLS, aiohttp client errors...
            raise PushTemporaryError(type(exc).__name__) from exc

    return send


async def _reason(exc) -> str:
    """The push service's own short explanation, when it gives one."""
    try:
        reason = json.loads(await exc.response.text()).get("reason")
    except Exception:
        return ""
    return str(reason)[:60] if reason else ""


def contact_is_usable(vapid, contact: str) -> bool:
    """Whether this contact can be signed into a VAPID token at all. Checked
    once at startup so a typo shows up in the log, not as silent failures."""
    try:
        vapid.sign({"sub": contact, "aud": "https://push.example"})
    except Exception:
        return False
    return True


class PushService:
    def __init__(
        self,
        push_store: PushStore,
        *,
        transport: Transport | None = None,
        public_key: str | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        queue_size: int = QUEUE_SIZE,
        still_active: StillActive | None = None,
    ):
        self.store = push_store
        self.transport = transport
        self.public_key = public_key
        self._clock = clock
        self._sleep = sleep
        self._queue: asyncio.Queue[_Job] = asyncio.Queue(maxsize=queue_size)
        # Jobs waiting out CONFIRM_SECONDS. Bounded like the queue.
        self._waiting: list[_Job] = []
        self._max_waiting = queue_size
        # Set by create_app. Without it, events that need confirming are skipped.
        self.still_active = still_active

    @classmethod
    def from_settings(cls, settings, push_store: PushStore) -> PushService:
        """Disabled (no transport) unless explicitly switched on and usable."""
        if not settings.web_push_enabled:
            return cls(push_store)
        contact = (settings.web_push_contact or "").strip()
        if not contact.startswith(("mailto:", "https://")):
            logger.warning(
                "WEB_PUSH_ENABLED is set but WEB_PUSH_CONTACT is not a mailto: or https:// "
                "address; Web Push stays off"
            )
            return cls(push_store)
        try:
            vapid = load_or_create_vapid(settings.vapid_key_path)
            if not contact_is_usable(vapid, contact):
                logger.warning(
                    "WEB_PUSH_CONTACT must be mailto:you@your-domain or https://your-domain "
                    "(no path); Web Push stays off"
                )
                return cls(push_store)
            return cls(
                push_store,
                transport=make_pywebpush_transport(vapid, contact),
                public_key=application_server_key(vapid),
            )
        except Exception:
            logger.exception("Could not set up Web Push; it stays off")
            return cls(push_store)

    @property
    def available(self) -> bool:
        return self.transport is not None and bool(self.public_key)

    def enqueue(self, account_id: int | None, events: Iterable[Any]) -> None:
        """Called from the poll loop right after a reading is committed.
        Must stay cheap and must not raise."""
        if not self.available or not account_id:
            return
        try:
            events = list(events)
            started = {(event.device_serial, event.event_type) for event in events}
            for event in events:
                if event.event_type not in PUSH_EVENTS:
                    continue
                if (event.device_serial, SUPERSEDED_BY.get(event.event_type)) in started:
                    continue
                wait = CONFIRM_SECONDS.get(event.event_type, 0.0)
                job = _Job(
                    int(account_id), event.device_serial, event.event_type, event.recorded_at,
                    not_before=self._clock() + wait if wait else 0.0,
                )
                try:
                    self._queue.put_nowait(job)
                except asyncio.QueueFull:
                    logger.warning("push queue full; dropping %s", event.event_type)
        except Exception:
            logger.exception("could not queue push events")

    async def run(self) -> None:
        """Worker loop. One bad job never ends it."""
        while True:
            job = await self._next_due()
            try:
                await self._deliver(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("push delivery failed for %s", job.event_type)

    def _park(self, job: _Job) -> None:
        if len(self._waiting) >= self._max_waiting:
            logger.warning("too many push events waiting; dropping %s", job.event_type)
            return
        self._waiting.append(job)

    def _pop_due(self) -> _Job | None:
        now = self._clock()
        for index, job in enumerate(self._waiting):
            if job.not_before <= now:
                return self._waiting.pop(index)
        return None

    async def _next_due(self) -> _Job:
        """The next job whose wait is over; parks the ones still confirming."""
        while True:
            due = self._pop_due()
            if due is not None:
                return due
            timeout = None
            if self._waiting:
                soonest = min(job.not_before for job in self._waiting)
                timeout = max(0.05, soonest - self._clock())
            try:
                job = await asyncio.wait_for(self._queue.get(), timeout)
            except TimeoutError:
                continue
            self._queue.task_done()
            if job.not_before <= self._clock():
                return job
            self._park(job)

    async def drain(self) -> None:
        """Process everything that is due right now (tests; not used by the
        app). Jobs still confirming stay parked until the clock reaches them."""
        while not self._queue.empty():
            self._park(self._queue.get_nowait())
            self._queue.task_done()
        while (job := self._pop_due()) is not None:
            await self._deliver(job)

    def _is_current(self, recorded_at: str) -> bool:
        try:
            moment = datetime.fromisoformat(recorded_at)
        except (TypeError, ValueError):
            return False
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        age = self._clock() - moment.timestamp()
        return -FUTURE_TOLERANCE_SECONDS <= age <= MAX_EVENT_AGE_SECONDS

    async def _deliver(self, job: _Job) -> None:
        if not self.available or job.event_type not in PUSH_EVENTS:
            return
        if not self._is_current(job.recorded_at):
            return
        if job.event_type in CONFIRM_SECONDS and not await self._confirmed(job):
            return
        oxygen = job.event_type in OXYGEN_EVENTS
        subscriptions = await self.store.subscriptions_for_account(job.account_id, oxygen_only=oxygen)
        if not subscriptions:
            return
        if not await self.store.claim_delivery(
            job.account_id,
            job.device_serial,
            job.event_type,
            now=self._clock(),
            cooldown_seconds=OXYGEN_COOLDOWN_SECONDS if oxygen else COOLDOWN_SECONDS,
        ):
            return
        payload = _payload(PUSH_EVENTS[job.event_type], tag=f"owlet-{job.event_type}")
        for subscription in subscriptions:
            await self._send(subscription, payload, urgency="high" if oxygen else "normal")

    async def _confirmed(self, job: _Job) -> bool:
        """Whether an event that had to wait has stayed true the whole time."""
        if self.still_active is None:
            return False
        try:
            return bool(
                await self.still_active(job.account_id, job.device_serial, job.event_type, job.recorded_at)
            )
        except Exception:
            logger.exception("could not confirm %s; not announcing it", job.event_type)
            return False

    async def send_test(self, subscription: dict[str, Any]) -> str:
        """One immediate test push to a single device. Returns 'sent', 'gone',
        or 'failed' — never raises to the request handler."""
        if not self.available:
            return "failed"
        return await self._send(subscription, _payload(TEST_BODY, tag="owlet-test"), retries=False)

    async def _send(
        self, subscription: dict[str, Any], payload: str, *, retries: bool = True, urgency: str = "normal"
    ) -> str:
        assert self.transport is not None
        endpoint = subscription["endpoint"]
        delays = RETRY_DELAYS if retries else ()
        for attempt in range(len(delays) + 1):
            try:
                await self.transport(subscription, payload, ttl=TTL_SECONDS, urgency=urgency)
            except PushGone:
                await self.store.delete_subscription(endpoint)
                logger.info("removed an expired push subscription")
                return "gone"
            except PushTemporaryError as exc:
                if attempt < len(delays):
                    await self._sleep(delays[attempt])
                    continue
                await self.store.record_result(endpoint, error=str(exc) or "temporary failure")
                return "failed"
            except Exception as exc:  # PushRejected, or a transport bug
                detail = str(exc) if isinstance(exc, PushRejected) else type(exc).__name__
                logger.warning("push rejected: %s", detail)
                await self.store.record_result(endpoint, error=str(exc) or type(exc).__name__)
                return "failed"
            else:
                await self.store.record_result(endpoint, error=None)
                return "sent"
        return "failed"


def _payload(body: str, *, tag: str) -> str:
    return json.dumps({"title": PUSH_TITLE, "body": body, "tag": tag})
