"""Web Push: everything here runs on synthetic readings and a fake transport.
Nothing talks to a real push service; the one end-to-end test posts to a
throwaway server on 127.0.0.1 to prove the real library wiring."""

import asyncio
import base64
import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from app import push as push_module
from app.auth_store import AuthStore
from app.main import create_app
from app.models import OwletReading
from app.poller import Poller
from app.push import (
    PushGone,
    PushRejected,
    PushService,
    PushTemporaryError,
    application_server_key,
    is_allowed_endpoint,
    load_or_create_vapid,
    make_pywebpush_transport,
)
from app.push_store import MAX_SUBSCRIPTIONS_PER_USER, PushStore
from app.security import hash_token, new_token
from app.store import ReadingStore
from tests.conftest import client_for, make_user
from tests.conftest import test_settings as make_settings

NOW = datetime(2026, 7, 2, 3, 0, 0, tzinfo=UTC)
ENDPOINT = "https://web.push.apple.com/QExample-device-token-1"
KEYS = {"p256dh": "B" + "A" * 86, "auth": "c" * 22}
SERIAL = "SYNTHETIC0001"


class FakeTransport:
    """Records every send; `script` lets a test queue failures per call."""

    def __init__(self):
        self.sent: list[tuple[str, dict, int]] = []
        self.urgencies: list[str] = []
        self.script: list[Exception | None] = []

    async def __call__(self, subscription, payload, *, ttl, urgency="normal"):
        outcome = self.script.pop(0) if self.script else None
        if outcome is not None:
            raise outcome
        self.sent.append((subscription["endpoint"], json.loads(payload), ttl))
        self.urgencies.append(urgency)


class Clock:
    def __init__(self, moment: datetime = NOW):
        self.moment = moment

    def __call__(self) -> float:
        return self.moment.timestamp()

    def advance(self, **kwargs) -> None:
        self.moment += timedelta(**kwargs)


@pytest.fixture
def bundle(tmp_path):
    db = tmp_path / "owlet.sqlite3"
    store, auth_store, push_store = ReadingStore(db), AuthStore(db), PushStore(db)
    transport, clock, naps = FakeTransport(), Clock(), []

    async def no_sleep(seconds):
        naps.append(seconds)

    service = PushService(
        push_store, transport=transport, public_key="test-public-key", clock=clock, sleep=no_sleep
    )
    app = create_app(
        store=store, settings=make_settings(), start_poller=False, auth_store=auth_store, push=service
    )
    return {
        "app": app, "store": store, "auth": auth_store, "push_store": push_store,
        "push": service, "transport": transport, "clock": clock, "naps": naps, "db": db,
    }


def reading(when: datetime, *, low_battery: bool, serial: str = SERIAL, **raw) -> OwletReading:
    return OwletReading(
        device_serial=serial,
        recorded_at=when,
        heart_rate=121,
        oxygen_saturation=97,
        battery=17,
        raw={"low_battery_alert": low_battery, **raw},
    )


async def owner_with_device(bundle, email="parent@example.test", endpoint=ENDPOINT):
    """A signed-in user with one linked account and one subscribed device."""
    await bundle["store"].init()
    await bundle["auth"].init()
    user, session = await make_user(bundle["auth"], email)
    account = await bundle["store"].create_account(email=f"sock-{email}", user_id=user["id"])
    client = client_for(bundle["app"], session)
    response = client.post("/api/push/subscribe", json={"endpoint": endpoint, "keys": KEYS})
    assert response.status_code == 200, response.text
    return user, account, client


async def collect(bundle, account, item: OwletReading) -> None:
    """What one poll cycle does: store the reading, offer its new events."""
    started = await bundle["store"].insert_reading(item, account_id=account["id"])
    bundle["push"].enqueue(account["id"], started)
    await bundle["push"].drain()


# ---------------------------------------------------------------- off by default


@pytest.mark.asyncio
async def test_push_is_off_unless_enabled(app_bundle):
    app, store, auth_store = app_bundle
    _user, session = await make_user(auth_store, "parent@example.test")
    client = client_for(app, session)

    assert client.get("/api/push/config").json() == {"enabled": False, "public_key": None}
    assert client.post("/api/push/subscribe", json={"endpoint": ENDPOINT, "keys": KEYS}).status_code == 404
    assert client.post("/api/push/test", json={"endpoint": ENDPOINT}).status_code == 404
    assert app.state.push.available is False
    # and the collector-side hook is inert
    app.state.push.enqueue(1, [reading(NOW, low_battery=True)])
    assert app.state.push._queue.empty()


def test_enabling_needs_a_real_contact(tmp_path):
    db = tmp_path / "owlet.sqlite3"
    for contact in (None, "", "admin@example.test", "http://example.test"):
        settings = make_settings(DATABASE_PATH=db, WEB_PUSH_ENABLED=True, WEB_PUSH_CONTACT=contact)
        assert PushService.from_settings(settings, PushStore(db)).available is False
    assert not (tmp_path / "vapid_private.pem").exists()
    # right prefix, but not something the signing library will put in a token
    for contact in ("mailto:nobody", "https://example.test/with/a/path"):
        settings = make_settings(DATABASE_PATH=db, WEB_PUSH_ENABLED=True, WEB_PUSH_CONTACT=contact)
        assert PushService.from_settings(settings, PushStore(db)).available is False
    settings = make_settings(DATABASE_PATH=db, WEB_PUSH_ENABLED=True, WEB_PUSH_CONTACT="https://example.test")
    assert PushService.from_settings(settings, PushStore(db)).available is True

    settings = make_settings(
        DATABASE_PATH=db, WEB_PUSH_ENABLED=True, WEB_PUSH_CONTACT="mailto:owner@example.test"
    )
    assert PushService.from_settings(settings, PushStore(db)).available is True


def test_vapid_key_is_private_and_survives_restarts(tmp_path):
    key_path = tmp_path / "data" / "vapid_private.pem"
    first = application_server_key(load_or_create_vapid(key_path))
    second = application_server_key(load_or_create_vapid(key_path))

    assert first == second
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600
    raw = base64.urlsafe_b64decode(first + "=" * (-len(first) % 4))
    assert len(raw) == 65 and raw[0] == 4  # uncompressed P-256 point


# ---------------------------------------------------------------- access control


@pytest.mark.asyncio
async def test_push_routes_need_a_session_and_have_no_share_twin(bundle):
    await bundle["store"].init()
    anonymous = client_for(bundle["app"])
    body = {"endpoint": ENDPOINT, "keys": KEYS}
    assert anonymous.get("/api/push/config").status_code == 401
    for path in ("/api/push/subscribe", "/api/push/unsubscribe", "/api/push/test"):
        assert anonymous.post(path, json=body).status_code == 401

    shared = create_app(
        store=bundle["store"],
        settings=make_settings(OWLET_SHARE_TOKEN="s" * 32),
        start_poller=False,
        auth_store=bundle["auth"],
        push=bundle["push"],
    )
    share_client = client_for(shared)
    assert share_client.get(f"/share/{'s' * 32}/api/health").status_code == 200
    for path in ("subscribe", "unsubscribe", "test", "config"):
        response = share_client.post(f"/share/{'s' * 32}/api/push/{path}", json=body)
        assert response.status_code in (404, 405)
    assert await bundle["push_store"].subscriptions_for_account(1) == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://web.push.apple.com/abc",              # not https
        "https://127.0.0.1/abc",                      # local network
        "https://192.168.64.2:8888/api/health",
        "https://example.test/abc",                   # not a push service
        "https://web.push.apple.com.evil.test/abc",   # suffix trick
        "https://evilpush.apple.com/abc",
        "https://user:pw@fcm.googleapis.com/abc",     # credentials in URL
        "https://fcm.googleapis.com:8443/abc",        # odd port
        "file:///etc/passwd",
        "",
    ],
)
def test_only_real_push_services_are_accepted(endpoint):
    assert is_allowed_endpoint(endpoint) is False


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://web.push.apple.com/abc",
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
    ],
)
def test_known_push_services_are_accepted(endpoint):
    assert is_allowed_endpoint(endpoint) is True


@pytest.mark.asyncio
async def test_subscribe_rejects_bad_input(bundle):
    _user, _account, client = await owner_with_device(bundle)
    bad_endpoint = client.post("/api/push/subscribe", json={"endpoint": "https://10.0.0.5/x", "keys": KEYS})
    assert bad_endpoint.status_code == 400
    for keys in (None, {}, {"p256dh": "x"}, {"p256dh": "x" * 300, "auth": "y"}, "nope"):
        response = client.post("/api/push/subscribe", json={"endpoint": ENDPOINT + "b", "keys": keys})
        assert response.status_code == 400
    assert len(await bundle["push_store"].subscriptions_for_account(1)) == 1


@pytest.mark.asyncio
async def test_one_user_never_receives_or_controls_anothers_device(bundle):
    alice, alice_account, alice_client = await owner_with_device(bundle, "alice@example.test")
    bob_endpoint = "https://fcm.googleapis.com/fcm/send/bob-device"
    bob, bob_account, bob_client = await owner_with_device(bundle, "bob@example.test", bob_endpoint)

    await collect(bundle, alice_account, reading(NOW, low_battery=True))
    assert [endpoint for endpoint, _payload, _ttl in bundle["transport"].sent] == [ENDPOINT]

    # Bob can neither test nor remove Alice's device.
    assert bob_client.post("/api/push/test", json={"endpoint": ENDPOINT}).status_code == 404
    assert bob_client.post("/api/push/unsubscribe", json={"endpoint": ENDPOINT}).json()["removed"] is False
    assert len(await bundle["push_store"].subscriptions_for_account(alice_account["id"])) == 1


@pytest.mark.asyncio
async def test_a_shared_browser_belongs_to_whoever_subscribed_last(bundle):
    _alice, alice_account, _client = await owner_with_device(bundle, "alice@example.test")
    _bob, bob_account, _bob_client = await owner_with_device(bundle, "bob@example.test")  # same endpoint

    assert await bundle["push_store"].subscriptions_for_account(alice_account["id"]) == []
    assert len(await bundle["push_store"].subscriptions_for_account(bob_account["id"])) == 1


@pytest.mark.asyncio
async def test_signing_out_switches_off_that_device_only(bundle):
    """Server-side, so it holds even when the page is stale or has no JavaScript."""
    user, account, phone = await owner_with_device(bundle)
    laptop_endpoint = "https://fcm.googleapis.com/fcm/send/laptop"
    laptop = client_for(bundle["app"], (await _second_session(bundle, user)))
    assert laptop.post("/api/push/subscribe", json={"endpoint": laptop_endpoint, "keys": KEYS}).status_code == 200
    assert len(await bundle["push_store"].subscriptions_for_account(account["id"])) == 2

    assert phone.post("/auth/logout", follow_redirects=False).status_code == 303
    left = await bundle["push_store"].subscriptions_for_account(account["id"])
    assert [sub["endpoint"] for sub in left] == [laptop_endpoint]

    await collect(bundle, account, reading(NOW, low_battery=True))
    assert [endpoint for endpoint, _p, _t in bundle["transport"].sent] == [laptop_endpoint]


@pytest.mark.asyncio
async def test_sign_out_still_works_if_the_push_store_breaks(bundle):
    _user, _account, client = await owner_with_device(bundle)

    async def explode(_session_hash):
        raise RuntimeError("database is locked")

    bundle["push_store"].delete_for_session = explode
    assert client.post("/auth/logout", follow_redirects=False).status_code == 303
    assert client.get("/api/me").status_code == 401


async def _second_session(bundle, user) -> str:
    raw = new_token()
    await bundle["auth"].create_session(user["id"], hash_token(raw))
    return raw


@pytest.mark.asyncio
async def test_device_count_is_capped(bundle):
    user, _account, client = await owner_with_device(bundle)
    for i in range(MAX_SUBSCRIPTIONS_PER_USER - 1):
        await bundle["push_store"].save_subscription(
            user["id"], endpoint=f"https://fcm.googleapis.com/fcm/send/{i}", **KEYS
        )
    extra = {"endpoint": "https://fcm.googleapis.com/fcm/send/one-too-many", "keys": KEYS}
    assert client.post("/api/push/subscribe", json=extra).status_code == 409
    # re-subscribing an existing device still works at the cap
    assert client.post("/api/push/subscribe", json={"endpoint": ENDPOINT, "keys": KEYS}).status_code == 200


# ---------------------------------------------------------------- what gets sent


@pytest.mark.asyncio
async def test_low_battery_sends_one_generic_push(bundle):
    _user, account, _client = await owner_with_device(bundle)
    await collect(bundle, account, reading(NOW - timedelta(seconds=5), low_battery=False))
    assert bundle["transport"].sent == []

    await collect(bundle, account, reading(NOW, low_battery=True))
    await collect(bundle, account, reading(NOW + timedelta(seconds=5), low_battery=True))  # still low

    assert len(bundle["transport"].sent) == 1
    endpoint, payload, ttl = bundle["transport"].sent[0]
    assert endpoint == ENDPOINT and ttl == 300
    assert payload == {
        "title": "Owlet Dashboard",
        "body": "Sock battery is low. Open the dashboard to check.",
        "tag": "owlet-low_battery",
    }
    text = json.dumps(payload)
    assert not re.search(r"\d", text)          # no readings, percentages, times
    assert SERIAL not in text
    # the in-app notification row is still written exactly as before
    rows = await bundle["store"].get_notifications(hours=None, account_ids=[account["id"]])
    assert [row["event_type"] for row in rows["items"]] == ["low_battery"]


@pytest.mark.asyncio
async def test_only_allowlisted_events_are_pushed(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clinical_and_other = reading(
        NOW, low_battery=False, low_oxygen_alert=True, critical_oxygen_alert=True,
        low_heart_rate_alert=True, high_heart_rate_alert=True, high_oxygen_alert=True,
    )
    started = await bundle["store"].insert_reading(clinical_and_other, account_id=account["id"])
    assert {event.event_type for event in started} >= {
        "low_oxygen", "critical_oxygen", "low_heart_rate", "high_heart_rate", "high_oxygen",
    }

    bundle["push"].enqueue(account["id"], started)
    await bundle["push"].drain()
    # Oxygen alerts need the device to opt in (below); the rest are never pushed.
    assert bundle["transport"].sent == []
    assert set(push_module.PUSH_EVENTS) == {
        "low_battery", "critical_battery", "sock_disconnected", "sock_off", "lost_power",
        *push_module.OXYGEN_EVENTS,
    }
    assert push_module.OXYGEN_EVENTS == {"low_oxygen", "critical_oxygen", "custom_low_oxygen"}


# ------------------------------------------------------- oxygen alerts (opt-in)

OXYGEN_URL = "/api/push/oxygen-alerts"


def oxygen_reading(when: datetime, *, alert: bool, spo2: float = 97) -> OwletReading:
    return OwletReading(
        device_serial=SERIAL, recorded_at=when, heart_rate=121, oxygen_saturation=spo2, battery=80,
        raw={"low_oxygen_alert": alert},
    )


@pytest.mark.asyncio
async def test_oxygen_alerts_are_off_until_a_device_turns_them_on(bundle):
    user, account, client = await owner_with_device(bundle)
    assert await bundle["push_store"].oxygen_alerts_enabled(ENDPOINT, user_id=user["id"]) is False

    await collect(bundle, account, oxygen_reading(NOW, alert=True))
    assert bundle["transport"].sent == []
    # Nobody was told, so no cooldown was spent either.
    await collect(bundle, account, oxygen_reading(NOW + timedelta(seconds=5), alert=False))

    assert client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True}).json() == {
        "ok": True, "oxygen_alerts": True,
    }
    bundle["clock"].advance(seconds=10)
    await collect(bundle, account, oxygen_reading(NOW + timedelta(seconds=10), alert=True))

    assert len(bundle["transport"].sent) == 1
    endpoint, payload, ttl = bundle["transport"].sent[0]
    assert endpoint == ENDPOINT and ttl == 300
    assert payload == {
        "title": "Owlet Dashboard",
        "body": "Low oxygen alert. Open the dashboard to check.",
        "tag": "owlet-low_oxygen",
    }
    assert not re.search(r"\d", json.dumps(payload)) and SERIAL not in json.dumps(payload)
    assert bundle["transport"].urgencies == ["high"]


@pytest.mark.asyncio
async def test_oxygen_alerts_reach_only_the_devices_that_opted_in(bundle):
    user, account, phone = await owner_with_device(bundle)
    laptop_endpoint = "https://fcm.googleapis.com/fcm/send/laptop"
    laptop = client_for(bundle["app"], await _second_session(bundle, user))
    assert laptop.post("/api/push/subscribe", json={"endpoint": laptop_endpoint, "keys": KEYS}).status_code == 200
    assert phone.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True}).status_code == 200

    await collect(bundle, account, oxygen_reading(NOW, alert=True))
    assert [endpoint for endpoint, _p, _t in bundle["transport"].sent] == [ENDPOINT]

    # Device events still go to every subscribed device, at normal urgency.
    await collect(bundle, account, reading(NOW + timedelta(seconds=5), low_battery=True))
    assert [endpoint for endpoint, _p, _t in bundle["transport"].sent][1:] == [ENDPOINT, laptop_endpoint]
    assert bundle["transport"].urgencies == ["high", "normal", "normal"]


@pytest.mark.asyncio
async def test_oxygen_choice_survives_a_reload_but_not_a_change_of_hands(bundle):
    user, _account, client = await owner_with_device(bundle)
    assert client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True}).status_code == 200

    # The page re-sends its subscription on every load; that must keep the choice.
    again = client.post("/api/push/subscribe", json={"endpoint": ENDPOINT, "keys": KEYS})
    assert again.json() == {"ok": True, "oxygen_alerts": True}
    assert client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": False}).json()["oxygen_alerts"] is False
    assert client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True}).status_code == 200

    # Someone else signs in on the same browser: their copy starts with it off.
    _other, _other_account, other_client = await owner_with_device(bundle, email="other@example.test")
    other = (await bundle["auth"].get_user_by_email("other@example.test"))["id"]
    assert await bundle["push_store"].oxygen_alerts_enabled(ENDPOINT, user_id=other) is False
    assert await bundle["push_store"].oxygen_alerts_enabled(ENDPOINT, user_id=user["id"]) is None
    assert other_client.post("/api/push/subscribe", json={"endpoint": ENDPOINT, "keys": KEYS}).json() == {
        "ok": True, "oxygen_alerts": False,
    }


@pytest.mark.asyncio
async def test_oxygen_choice_is_per_user_and_validated(bundle):
    _user, _account, client = await owner_with_device(bundle)
    _other, _other_account, other_client = await owner_with_device(
        bundle, email="other@example.test", endpoint="https://web.push.apple.com/QOther-device"
    )
    # Another user's device, an unknown device, a bad value, no session.
    assert other_client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True}).status_code == 404
    assert client.post(OXYGEN_URL, json={"endpoint": ENDPOINT + "x", "enabled": True}).status_code == 404
    assert client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": "yes"}).status_code == 400
    assert client_for(bundle["app"]).post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True}).status_code == 401
    assert not any(
        "/share/" in getattr(route, "path", "") and "push" in getattr(route, "path", "")
        for route in bundle["app"].routes
    )


@pytest.mark.asyncio
async def test_oxygen_alert_is_announced_when_it_starts_not_while_it_lasts(bundle):
    _user, account, client = await owner_with_device(bundle)
    client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True})
    clock = bundle["clock"]

    for step in range(4):  # the alert stays on for four polls
        clock.moment = NOW + timedelta(seconds=5 * step)
        await collect(bundle, account, oxygen_reading(clock.moment, alert=True))
    assert len(bundle["transport"].sent) == 1

    # It clears and comes straight back: inside the short oxygen cooldown, quiet.
    clock.moment = NOW + timedelta(seconds=60)
    await collect(bundle, account, oxygen_reading(clock.moment, alert=False))
    clock.moment = NOW + timedelta(seconds=65)
    await collect(bundle, account, oxygen_reading(clock.moment, alert=True))
    assert len(bundle["transport"].sent) == 1

    # A new episode after the cooldown is announced again (sooner than device events).
    clock.moment = NOW + timedelta(seconds=push_module.OXYGEN_COOLDOWN_SECONDS + 70)
    await collect(bundle, account, oxygen_reading(clock.moment, alert=False))
    clock.moment += timedelta(seconds=5)
    await collect(bundle, account, oxygen_reading(clock.moment, alert=True))
    assert len(bundle["transport"].sent) == 2
    assert push_module.OXYGEN_COOLDOWN_SECONDS < push_module.COOLDOWN_SECONDS


@pytest.mark.asyncio
async def test_the_dashboards_own_low_oxygen_level_is_pushed_to_opted_in_devices(bundle):
    """The poller writes a 'custom_low_oxygen' row when a reading crosses the
    level chosen in Settings; that same moment is offered to Web Push."""
    _user, account, client = await owner_with_device(bundle)
    client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True})
    await bundle["store"].update_account_preferences(
        account["id"], dashboard_preferences={"o2_alert_threshold": 92}
    )
    poller = Poller(
        bundle["store"], read_once=None, account_id=account["id"], event_sink=bundle["push"].enqueue
    )

    await poller._check_custom_alert(oxygen_reading(NOW, alert=False, spo2=96))
    await bundle["push"].drain()
    assert bundle["transport"].sent == []

    await poller._check_custom_alert(oxygen_reading(NOW + timedelta(seconds=5), alert=False, spo2=90))
    await poller._check_custom_alert(oxygen_reading(NOW + timedelta(seconds=10), alert=False, spo2=89))
    await bundle["push"].drain()

    assert len(bundle["transport"].sent) == 1
    _endpoint, payload, _ttl = bundle["transport"].sent[0]
    assert payload["body"] == "Oxygen went below your alert level. Open the dashboard to check."
    assert payload["tag"] == "owlet-custom_low_oxygen"
    assert not re.search(r"\d", json.dumps(payload))   # neither the reading nor the level
    rows = await bundle["store"].get_notifications(hours=None, account_ids=[account["id"]])
    assert [row["event_type"] for row in rows["items"]] == ["custom_low_oxygen"]


@pytest.mark.asyncio
async def test_an_imported_or_stale_oxygen_alert_is_never_pushed(bundle):
    _user, account, client = await owner_with_device(bundle)
    client.post(OXYGEN_URL, json={"endpoint": ENDPOINT, "enabled": True})
    old = NOW - timedelta(seconds=push_module.MAX_EVENT_AGE_SECONDS + 60)
    await collect(bundle, account, oxygen_reading(old, alert=True))
    assert bundle["transport"].sent == []


# ------------------------------------------------------- other device events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flag", "event_type", "body"),
    [
        ("critical_battery_alert", "critical_battery", "Sock battery is critically low. Open the dashboard to check."),
        ("lost_power_alert", "lost_power", "The Base Station lost power. Open the dashboard to check."),
    ],
)
async def test_battery_and_base_station_events_are_announced_at_once(bundle, flag, event_type, body):
    _user, account, _client = await owner_with_device(bundle)
    await collect(bundle, account, reading(NOW - timedelta(seconds=5), low_battery=False))
    await collect(bundle, account, reading(NOW, low_battery=False, **{flag: True}))
    await collect(bundle, account, reading(NOW + timedelta(seconds=5), low_battery=False, **{flag: True}))

    assert len(bundle["transport"].sent) == 1    # once, not on every poll it lasts
    _endpoint, payload, _ttl = bundle["transport"].sent[0]
    assert payload == {"title": "Owlet Dashboard", "body": body, "tag": f"owlet-{event_type}"}
    assert not re.search(r"\d", json.dumps(payload)) and SERIAL not in json.dumps(payload)
    assert bundle["transport"].urgencies == ["normal"]


@pytest.mark.asyncio
async def test_low_and_critical_starting_together_send_one_push(bundle):
    _user, account, client = await owner_with_device(bundle)
    client.post("/api/push/oxygen-alerts", json={"endpoint": ENDPOINT, "enabled": True})
    both = reading(
        NOW, low_battery=True, critical_battery_alert=True,
        low_oxygen_alert=True, critical_oxygen_alert=True,
    )
    await collect(bundle, account, both)
    assert sorted(payload["tag"] for _e, payload, _t in bundle["transport"].sent) == [
        "owlet-critical_battery", "owlet-critical_oxygen",
    ]
    # Low first and critical later are two separate moments: both are announced.
    other = "OTHERSOCK0002"
    await collect(bundle, account, reading(NOW, low_battery=True, serial=other))
    await collect(
        bundle, account,
        reading(NOW + timedelta(seconds=5), low_battery=True, serial=other, critical_battery_alert=True),
    )
    assert [payload["tag"] for _e, payload, _t in bundle["transport"].sent][2:] == [
        "owlet-low_battery", "owlet-critical_battery",
    ]


@pytest.mark.asyncio
async def test_sock_off_is_announced_only_if_it_stays_off_and_undocked(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_off=True))
    assert bundle["transport"].sent == []        # may be on its way to the charger

    clock.advance(seconds=61)
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_off=True))
    assert len(bundle["transport"].sent) == 1
    assert bundle["transport"].sent[0][1]["body"] == "The sock is off. Open the dashboard to check."


@pytest.mark.asyncio
async def test_sock_taken_off_and_put_on_its_charger_is_not_announced(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_off=True))
    clock.advance(seconds=30)
    docked = reading(clock.moment, low_battery=False, sock_off=True)
    docked.charging = True
    await collect(bundle, account, docked)
    clock.advance(seconds=40)
    still_docked = reading(clock.moment, low_battery=False, sock_off=True)
    still_docked.charging = True
    await collect(bundle, account, still_docked)
    assert bundle["transport"].sent == []


# ------------------------------------------------------- sock stopped reporting


@pytest.mark.asyncio
async def test_sock_disconnect_is_announced_only_after_it_lasts(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    await collect(bundle, account, reading(clock.moment, low_battery=False))
    clock.advance(seconds=5)
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    assert bundle["transport"].sent == []       # not yet: it may come straight back

    clock.advance(seconds=30)
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    assert bundle["transport"].sent == []       # still inside the wait

    clock.advance(seconds=31)
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    assert len(bundle["transport"].sent) == 1
    _endpoint, payload, _ttl = bundle["transport"].sent[0]
    assert payload == {
        "title": "Owlet Dashboard",
        "body": "The sock stopped reporting. Open the dashboard to check.",
        "tag": "owlet-sock_disconnected",
    }
    text = json.dumps(payload)
    assert not re.search(r"\d", text) and SERIAL not in text

    clock.advance(seconds=60)                    # still disconnected: no repeat
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    assert len(bundle["transport"].sent) == 1


@pytest.mark.asyncio
async def test_sock_disconnect_with_no_newer_reading_is_still_announced(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    clock.advance(seconds=61)                    # nothing else arrives at all
    await bundle["push"].drain()
    assert len(bundle["transport"].sent) == 1


@pytest.mark.asyncio
async def test_a_brief_sock_disconnect_is_not_announced(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    clock.advance(seconds=20)
    await collect(bundle, account, reading(clock.moment, low_battery=False))   # back again
    clock.advance(seconds=60)
    await collect(bundle, account, reading(clock.moment, low_battery=False))
    assert bundle["transport"].sent == []


@pytest.mark.asyncio
async def test_a_brief_reconnect_does_not_bring_the_next_disconnect_forward(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    clock.advance(seconds=50)
    await collect(bundle, account, reading(clock.moment, low_battery=False))   # back for a moment
    clock.advance(seconds=8)
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    clock.advance(seconds=3)       # the first wait is over, but this drop is 3 seconds old
    await bundle["push"].drain()
    assert bundle["transport"].sent == []

    clock.advance(seconds=58)      # now the second drop has lasted its own minute
    await bundle["push"].drain()
    assert [payload["tag"] for _e, payload, _t in bundle["transport"].sent] == ["owlet-sock_disconnected"]


@pytest.mark.asyncio
async def test_sock_on_its_charger_is_not_announced(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    docked = reading(clock.moment, low_battery=False, sock_disconnected=True)
    docked.charging = True
    await collect(bundle, account, docked)
    clock.advance(seconds=61)
    later = reading(clock.moment, low_battery=False, sock_disconnected=True)
    later.charging = True
    await collect(bundle, account, later)
    assert bundle["transport"].sent == []


@pytest.mark.asyncio
async def test_unconfirmable_events_are_skipped_not_guessed(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]

    async def broken(*_args):
        raise RuntimeError("database is locked")

    bundle["push"].still_active = broken
    await collect(bundle, account, reading(clock.moment, low_battery=False, sock_disconnected=True))
    clock.advance(seconds=61)
    await bundle["push"].drain()
    assert bundle["transport"].sent == []


@pytest.mark.asyncio
async def test_worker_delivers_a_waiting_event_once_its_wait_is_over(tmp_path, monkeypatch):
    """The real worker loop on the real clock, with a very short wait."""
    monkeypatch.setitem(push_module.CONFIRM_SECONDS, "sock_disconnected", 0.2)
    db = tmp_path / "owlet.sqlite3"
    store, auth_store, push_store = ReadingStore(db), AuthStore(db), PushStore(db)
    transport = FakeTransport()
    service = PushService(push_store, transport=transport, public_key="test-public-key")
    app = create_app(
        store=store, settings=make_settings(), start_poller=False, auth_store=auth_store, push=service
    )
    live = {"app": app, "store": store, "auth": auth_store, "push_store": push_store}
    _user, account, _client = await owner_with_device(live)

    now = datetime.now(UTC)
    started = await store.insert_reading(
        reading(now, low_battery=True, sock_disconnected=True), account_id=account["id"]
    )
    worker = asyncio.create_task(service.run())
    try:
        service.enqueue(account["id"], started)
        await asyncio.sleep(0.1)
        assert [payload["tag"] for _e, payload, _t in transport.sent] == ["owlet-low_battery"]
        await asyncio.sleep(0.4)
        assert [payload["tag"] for _e, payload, _t in transport.sent] == [
            "owlet-low_battery", "owlet-sock_disconnected",
        ]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_old_events_are_not_announced(bundle):
    _user, account, _client = await owner_with_device(bundle)
    await collect(bundle, account, reading(NOW - timedelta(minutes=6), low_battery=True))
    await collect(bundle, account, reading(NOW + timedelta(minutes=5), low_battery=True, serial="OTHER"))
    assert bundle["transport"].sent == []


@pytest.mark.asyncio
async def test_cooldown_holds_across_flapping_and_restarts(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]

    async def flap():
        await collect(bundle, account, reading(clock.moment, low_battery=True))
        clock.advance(seconds=10)
        await collect(bundle, account, reading(clock.moment, low_battery=False))
        clock.advance(seconds=10)

    await flap()
    await flap()
    await flap()
    assert len(bundle["transport"].sent) == 1

    # "Restart": a brand-new service over the same database still remembers.
    restarted = PushService(
        PushStore(bundle["db"]), transport=bundle["transport"], public_key="k", clock=clock
    )
    started = await bundle["store"].insert_reading(
        reading(clock.moment, low_battery=True), account_id=account["id"]
    )
    restarted.enqueue(account["id"], started)
    await restarted.drain()
    assert len(bundle["transport"].sent) == 1

    clock.advance(minutes=31)
    await collect(bundle, account, reading(clock.moment, low_battery=False))
    clock.advance(seconds=5)
    await collect(bundle, account, reading(clock.moment, low_battery=True))
    assert len(bundle["transport"].sent) == 2


@pytest.mark.asyncio
async def test_rebuilding_notifications_or_importing_history_sends_nothing(bundle):
    _user, account, _client = await owner_with_device(bundle)
    clock = bundle["clock"]
    await collect(bundle, account, reading(clock.moment, low_battery=True))
    assert len(bundle["transport"].sent) == 1

    # Force the store's "wipe and re-derive every notification" migration path.
    async with aiosqlite.connect(bundle["db"]) as db:
        await db.execute("DELETE FROM metadata WHERE key = 'notifications_schema_version'")
        await db.commit()
    rebuilt = ReadingStore(bundle["db"])
    await rebuilt.init()
    rows = await rebuilt.get_notifications(hours=None, account_ids=[account["id"]])
    assert [row["event_type"] for row in rows["items"]] == ["low_battery"]  # really rebuilt

    await bundle["push"].drain()
    assert bundle["push"]._queue.empty()
    assert len(bundle["transport"].sent) == 1


@pytest.mark.asyncio
async def test_unsubscribe_stops_delivery(bundle):
    _user, account, client = await owner_with_device(bundle)
    assert client.post("/api/push/unsubscribe", json={"endpoint": ENDPOINT}).json() == {
        "ok": True, "removed": True,
    }
    await collect(bundle, account, reading(NOW, low_battery=True))
    assert bundle["transport"].sent == []


# ---------------------------------------------------------------- failures


@pytest.mark.asyncio
async def test_expired_subscription_is_removed(bundle):
    _user, account, _client = await owner_with_device(bundle)
    bundle["transport"].script = [PushGone()]
    await collect(bundle, account, reading(NOW, low_battery=True))

    assert bundle["transport"].sent == []
    assert await bundle["push_store"].subscriptions_for_account(account["id"]) == []


@pytest.mark.asyncio
async def test_temporary_failures_retry_then_give_up_quietly(bundle):
    _user, account, _client = await owner_with_device(bundle)
    bundle["transport"].script = [PushTemporaryError("503"), None]
    await collect(bundle, account, reading(NOW, low_battery=True))
    assert len(bundle["transport"].sent) == 1 and bundle["naps"] == [2.0]

    bundle["clock"].advance(minutes=31)
    bundle["naps"].clear()
    bundle["transport"].script = [PushTemporaryError("503")] * 3
    await collect(bundle, account, reading(bundle["clock"].moment, low_battery=False))
    await collect(bundle, account, reading(bundle["clock"].moment + timedelta(seconds=1), low_battery=True))

    assert len(bundle["transport"].sent) == 1          # nothing new got through
    assert bundle["naps"] == [2.0, 8.0]                # bounded, then stop
    assert len(await bundle["push_store"].subscriptions_for_account(account["id"])) == 1


@pytest.mark.asyncio
async def test_rejections_and_transport_bugs_never_escape(bundle):
    _user, account, _client = await owner_with_device(bundle)
    bundle["transport"].script = [PushRejected("403")]
    await collect(bundle, account, reading(NOW, low_battery=True))

    bundle["clock"].advance(minutes=31)
    bundle["transport"].script = [RuntimeError("boom")]
    await collect(bundle, account, reading(bundle["clock"].moment, low_battery=False))
    await collect(bundle, account, reading(bundle["clock"].moment + timedelta(seconds=1), low_battery=True))

    assert bundle["transport"].sent == []
    readings = await bundle["store"].get_readings(hours=24 * 365 * 5, limit=50, account_ids=[account["id"]])
    assert len(readings) == 3  # every reading still stored


@pytest.mark.asyncio
async def test_poll_loop_survives_a_broken_sink_and_a_full_queue(bundle):
    _user, account, _client = await owner_with_device(bundle)
    store = bundle["store"]

    def broken_sink(_account_id, _events):
        raise RuntimeError("sink exploded")

    poller = Poller(store, read_once=None, account_id=account["id"], event_sink=broken_sink)
    started = await store.insert_reading(reading(NOW, low_battery=True), account_id=account["id"])
    poller._announce(started)  # must not raise

    tiny = PushService(bundle["push_store"], transport=bundle["transport"], public_key="k", queue_size=1)
    events = started * 5
    tiny.enqueue(account["id"], events)  # overflow is dropped, not raised
    assert tiny._queue.qsize() == 1

    # A store that returns nothing (as older fakes do) is fine too.
    Poller(store, read_once=None, account_id=account["id"], event_sink=broken_sink)._announce(None)


@pytest.mark.asyncio
async def test_poller_feeds_the_sink_from_a_real_cycle(bundle):
    _user, account, _client = await owner_with_device(bundle)
    seen = []

    async def read_once():
        return reading(NOW, low_battery=True)

    poller = Poller(
        bundle["store"], read_once=read_once, interval_seconds=3600, account_id=account["id"],
        event_sink=lambda account_id, events: seen.append((account_id, [e.event_type for e in events])),
    )
    poller.start()
    for _ in range(200):
        if seen:
            break
        await asyncio.sleep(0.01)
    await poller.stop(drain_timeout=1.0)
    assert seen == [(account["id"], ["low_battery"])]


# ---------------------------------------------------------------- test button


@pytest.mark.asyncio
async def test_test_button_reaches_only_that_device(bundle):
    user, _account, client = await owner_with_device(bundle)
    other = "https://fcm.googleapis.com/fcm/send/second-device"
    await bundle["push_store"].save_subscription(user["id"], endpoint=other, **KEYS)

    assert client.post("/api/push/test", json={"endpoint": other}).status_code == 200
    assert [endpoint for endpoint, _p, _t in bundle["transport"].sent] == [other]
    assert bundle["transport"].sent[0][1]["tag"] == "owlet-test"
    assert client.post("/api/push/test", json={"endpoint": "https://fcm.googleapis.com/x"}).status_code == 404


@pytest.mark.asyncio
async def test_test_button_reports_failures_and_is_rate_limited(bundle):
    _user, _account, client = await owner_with_device(bundle)
    bundle["transport"].script = [PushTemporaryError("timeout"), PushGone()]
    assert client.post("/api/push/test", json={"endpoint": ENDPOINT}).status_code == 502
    assert bundle["naps"] == []  # a button press never sits in retries
    assert client.post("/api/push/test", json={"endpoint": ENDPOINT}).status_code == 410

    client.post("/api/push/subscribe", json={"endpoint": ENDPOINT, "keys": KEYS})
    codes = [client.post("/api/push/test", json={"endpoint": ENDPOINT}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]


# ---------------------------------------------------------------- client assets


@pytest.mark.asyncio
async def test_service_worker_and_settings_carry_the_push_pieces(bundle):
    _user, _account, client = await owner_with_device(bundle)
    worker = client.get("/sw.js").text
    assert "addEventListener('push'" in worker
    assert "addEventListener('notificationclick'" in worker
    assert "openWindow('/')" in worker  # never a URL from the payload

    page = client.get("/").text
    assert 'id="pushRow" hidden' in page
    assert "/api/push/config" in page
    # signing out unsubscribes this device before the session ends
    assert "form.pp-signout" in page and 'class="pp-signout"' in page


# ---------------------------------------------------------------- real library


@pytest.mark.asyncio
async def test_real_transport_encrypts_signs_and_maps_statuses(tmp_path):
    """The only test using pywebpush for real: it posts to a local fake push
    service, which decrypts the body the way a browser would."""
    import http_ece
    from aiohttp import web
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    device_key = ec.generate_private_key(ec.SECP256R1())
    auth_secret = os.urandom(16)
    keys = {
        "p256dh": b64(device_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )),
        "auth": b64(auth_secret),
    }
    received, statuses = [], [201, 410, 404, 503, 429, 403, 400, 400]

    async def handler(request):
        received.append((request.headers.copy(), await request.read()))  # case-insensitive
        status = statuses.pop(0)
        if status == 403:  # what Apple answers to a placeholder contact
            return web.json_response({"reason": "BadJwtToken"}, status=403)
        if status == 400:
            reason = "VapidPkHashMismatch" if len(received) == 7 else "BadRequest"
            return web.json_response({"reason": reason}, status=400)
        return web.Response(status=status)

    server = web.Application()
    server.router.add_post("/push/{token}", handler)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        subscription = {"endpoint": f"http://127.0.0.1:{port}/push/device", "keys": keys}
        vapid = load_or_create_vapid(tmp_path / "vapid_private.pem")
        send = make_pywebpush_transport(vapid, "mailto:owner@example.test")
        payload = json.dumps({"title": "Owlet Dashboard", "body": "synthetic", "tag": "owlet-test"})

        await send(subscription, payload, ttl=300)
        for expected in (PushGone, PushGone, PushTemporaryError, PushTemporaryError):
            with pytest.raises(expected):
                await send(subscription, payload, ttl=300)
        with pytest.raises(PushRejected, match=r"status 403 \(BadJwtToken\)"):
            await send(subscription, payload, ttl=300)
        with pytest.raises(PushGone):
            await send(subscription, payload, ttl=300)
        with pytest.raises(PushRejected, match=r"status 400 \(BadRequest\)"):
            await send(subscription, payload, ttl=300)
    finally:
        await runner.cleanup()

    headers, body = received[0]
    assert headers["TTL"] == "300" and headers["Urgency"] == "normal"
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["Authorization"].startswith("vapid t=")
    assert application_server_key(vapid) in headers["Authorization"]
    assert b"synthetic" not in body  # encrypted on the wire
    clear = http_ece.decrypt(body, private_key=device_key, auth_secret=auth_secret, version="aes128gcm")
    assert json.loads(clear) == json.loads(payload)

    # Unreachable push service -> temporary, not a crash.
    dead = {"endpoint": "http://127.0.0.1:9/push/device", "keys": keys}
    with pytest.raises(PushTemporaryError):
        await send(dead, payload, ttl=300)
