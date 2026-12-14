"""The collector keeps going when Owlet hangs, sends odd values or rate limits.

Everything talks to a tiny server on localhost: no Owlet account, no network.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest
from aiohttp import web
from pyowletapi.sock import Sock

from app import owlet_client
from app.owlet_client import OwletClient, OwletPaused, _retry_after_seconds, _TolerantSock
from app.poller import Poller

VITALS = {"ox": 97, "hr": 120, "mv": 3, "bat": 80, "rsi": 40, "ss": 8, "chg": 0, "alrt": 0}


def _properties(vitals=VITALS, **extra):
    value = vitals if isinstance(vitals, str) else json.dumps(vitals)
    items = {"REAL_TIME_VITALS": {"value": value, "data_updated_at": "2026-03-09T20:00:00Z"}, **extra}
    return [{"property": {"name": name, **body}} for name, body in items.items()]


class FakeOwlet:
    """Stands in for Owlet's cloud. `answer` decides each properties response."""

    def __init__(self):
        self.calls = 0
        self.answer = lambda: web.json_response(_properties())

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if not request.path.endswith("/properties.json"):
            return web.json_response([])
        self.calls += 1
        result = self.answer()
        return await result if asyncio.iscoroutine(result) else result


@pytest.fixture
async def owlet(monkeypatch):
    monkeypatch.setattr(owlet_client, "REQUEST_TIMEOUT_SECONDS", 0.3)
    fake = FakeOwlet()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    client = OwletClient(api_token="synthetic", api_token_expiry=time.time() + 3600)
    client.api._api_url = f"http://127.0.0.1:{port}"  # noqa: SLF001
    client.sock = _TolerantSock(client.api, {"dsn": "TEST0001"})

    async def no_sign_in():  # the library signs in again after any refused request
        client.api._auth_token = "synthetic"  # noqa: SLF001

    monkeypatch.setattr(client.api, "authenticate", no_sign_in)
    fake.client = client
    yield fake
    await client.close()
    await runner.cleanup()


async def test_a_hung_connection_gives_up_and_the_next_poll_works(owlet):
    async def hang():
        await asyncio.sleep(1.5)
        return web.json_response(_properties())

    owlet.answer = hang
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await owlet.client.read_once()
    assert time.monotonic() - started < 2

    owlet.answer = lambda: web.json_response(_properties())
    reading = await owlet.client.read_once()
    assert (reading.heart_rate, reading.oxygen_saturation) == (120, 97)


async def test_an_unreadable_value_becomes_none_and_the_rest_is_kept(owlet):
    payload = _properties(
        {**VITALS, "mv": None, "rsi": "bad"},
        LOW_BATT_ALRT={"value": None},
        oem_sock_version={"value": '{"rev": 3}'},
    )
    owlet.answer = lambda: web.json_response(payload)

    plain = Sock(owlet.client.api, {"dsn": "TEST0001"})
    with pytest.raises((TypeError, ValueError)):        # what the library does on its own
        await plain.update_properties()

    response = await owlet.client.sock.update_properties()
    properties = response["properties"]
    assert properties["movement"] is None and properties["signal_strength"] is None
    assert properties["low_battery_alert"] is None
    assert (properties["heart_rate"], properties["oxygen_saturation"]) == (120.0, 97.0)
    assert response["raw_properties"]["REAL_TIME_VITALS"]["value"] == payload[0]["property"]["value"]  # raw untouched

    reading = await owlet.client.read_once()
    assert (reading.heart_rate, reading.oxygen_saturation, reading.battery) == (120, 97, 80)
    assert reading.movement is None


@pytest.mark.parametrize("vitals", ["not json", "null", "[1, 2]", None])
async def test_unreadable_vitals_still_give_a_reading(owlet, vitals):
    body = {"value": vitals, "data_updated_at": "never"}
    owlet.answer = lambda: web.json_response([{"property": {"name": "REAL_TIME_VITALS", **body}}])
    reading = await owlet.client.read_once()
    assert reading.device_serial == "TEST0001"
    assert reading.heart_rate is None and reading.oxygen_saturation is None


async def test_retry_after_sets_the_pause_and_owlet_is_left_alone(owlet, caplog):
    now = [1000.0]
    owlet.client._clock = lambda: now[0]  # noqa: SLF001
    owlet.answer = lambda: web.json_response({}, status=429, headers={"Retry-After": "120"})
    with caplog.at_level(logging.WARNING, logger="app.owlet_client"), pytest.raises(OwletPaused) as first:
        await owlet.client.read_once()
    assert first.value.retry_after == 120
    assert "status 429" in caplog.text and "120s" in caplog.text

    calls = owlet.calls
    now[0] += 119
    with pytest.raises(OwletPaused) as waiting:
        await owlet.client.read_once()
    assert owlet.calls == calls                      # no request while paused
    assert waiting.value.retry_after == pytest.approx(1)

    now[0] += 2
    owlet.answer = lambda: web.json_response(_properties())
    with caplog.at_level(logging.INFO, logger="app.owlet_client"):
        assert (await owlet.client.read_once()).heart_rate == 120
    assert "answering again" in caplog.text


async def test_without_retry_after_the_pause_doubles_caps_and_resets(owlet):
    now = [0.0]
    owlet.client._clock = lambda: now[0]  # noqa: SLF001
    waits = []
    for status in (429, 500, 502, 503, 504, 503, 503):
        owlet.answer = lambda status=status: web.json_response({}, status=status)
        with pytest.raises(OwletPaused) as paused:
            await owlet.client.read_once()
        waits.append(paused.value.retry_after)
        now[0] += paused.value.retry_after + 1
    assert waits == [30, 60, 120, 240, 480, 900, 900]

    owlet.answer = lambda: web.json_response(_properties())
    await owlet.client.read_once()
    owlet.answer = lambda: web.json_response({}, status=503)
    with pytest.raises(OwletPaused) as again:
        await owlet.client.read_once()
    assert again.value.retry_after == 30


async def test_other_refusals_are_not_treated_as_a_pause(owlet):
    owlet.answer = lambda: web.json_response({}, status=404)
    with pytest.raises(Exception) as failure:
        await owlet.client.read_once()
    assert not isinstance(failure.value, OwletPaused)
    owlet.answer = lambda: web.json_response(_properties())
    assert (await owlet.client.read_once()).heart_rate == 120       # and the next poll goes out


def test_retry_after_header_forms():
    assert _retry_after_seconds("45") == 45
    assert _retry_after_seconds(None) is None and _retry_after_seconds("soon") is None
    from email.utils import formatdate
    assert _retry_after_seconds(formatdate(time.time() + 90, usegmt=True)) == pytest.approx(90, abs=2)


async def test_a_pause_is_quiet_in_the_poller_and_leaves_the_account_alone(app_bundle, caplog):
    app, store, _ = app_bundle
    account = await store.create_account(email="family@example.test")
    polls = 0

    async def read_once():
        nonlocal polls
        polls += 1
        if polls == 2:
            raise TimeoutError
        raise OwletPaused("Owlet returned status 429; retrying in 30s", 30)

    poller = Poller(store, read_once, interval_seconds=0, account_id=account["id"])
    with caplog.at_level(logging.DEBUG, logger="app.poller"):
        poller.start()
        while polls < 3:
            await asyncio.sleep(0.01)
        await poller.stop()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "did not answer in time" in caplog.text
    assert (await store.get_account(account["id"]))["status"] != "needs_reauth"

async def test_partial_oxygen_data_does_not_invent_an_alert(owlet, app_bundle):
    _, store, _ = app_bundle
    account = await store.create_account(email="partial@example.test")
    owlet.answer = lambda: web.json_response(_properties(
        {**VITALS, "ox": "unknown"},
    ))

    reading = await owlet.client.read_once()
    assert reading.oxygen_saturation is None
    assert reading.heart_rate == 120
    assert await store.insert_reading(reading, account_id=account["id"]) == []


async def test_partial_oxygen_data_keeps_an_explicit_owlet_alert(owlet, app_bundle):
    _, store, _ = app_bundle
    account = await store.create_account(email="flag@example.test")
    owlet.answer = lambda: web.json_response(_properties(
        {**VITALS, "ox": "unknown"},
        LOW_OX_ALRT={"value": 1},
    ))

    reading = await owlet.client.read_once()
    assert reading.oxygen_saturation is None
    events = await store.insert_reading(reading, account_id=account["id"])
    assert [event.event_type for event in events] == ["low_oxygen"]
