import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.auth_store import AuthStore
from app.main import create_app
from app.models import normalize_reading
from app.store import ReadingStore
from tests.conftest import make_user
from tests.conftest import test_settings as make_settings

DASHBOARD_APIS = (
    "/api/summary?hours=24",
    "/api/insights?hours=24",
    "/api/widget?hours=24",
    "/api/oxygen-challenges?hours=24",
)


@pytest.fixture
async def signed_in(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    await store.init()
    user, session = await make_user(auth, "parent@example.test")
    account = await store.create_account(email="sock@example.test", user_id=user["id"])
    for minute in range(0, 60, 5):
        await store.insert_reading(
            normalize_reading(
                {"heart_rate": 120, "oxygen_saturation": 97, "last_updated": f"2026-07-02T00:{minute:02d}:00Z"},
                "SOCK1",
            ),
            account_id=account["id"],
        )
    app = create_app(store=store, settings=make_settings(), start_poller=False, auth_store=auth)
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set("owlet_session", session)
    return client


@pytest.mark.asyncio
async def test_malformed_challenge_time_is_rejected(signed_in):
    created = signed_in.post("/api/oxygen-challenges", json={"start_time": "yesterday 9pm"})
    assert created.status_code == 400

    challenge = signed_in.post("/api/oxygen-challenges", json={"start_time": "2026-07-02T00:10:00Z"}).json()
    patched = signed_in.patch(f"/api/oxygen-challenges/{challenge['id']}", json={"end_time": "later"})
    assert patched.status_code == 400


@pytest.mark.asyncio
async def test_challenge_time_without_an_offset_is_read_as_utc(signed_in):
    """What a script or an <input type="datetime-local"> naturally sends. It
    used to be stored as-is and then crash every endpoint that compares
    challenge windows with (timezone-aware) reading timestamps."""
    created = signed_in.post(
        "/api/oxygen-challenges",
        json={"start_time": "2026-07-02T00:10:00", "end_time": "2026-07-02T00:30:00"},
    )
    assert created.status_code == 200
    assert created.json()["start_time"] == "2026-07-02T00:10:00+00:00"
    assert created.json()["end_time"] == "2026-07-02T00:30:00+00:00"
    assert {path: signed_in.get(path).status_code for path in DASHBOARD_APIS} == dict.fromkeys(DASHBOARD_APIS, 200)


@pytest.mark.asyncio
async def test_a_challenge_already_stored_without_an_offset_no_longer_breaks_the_dashboard(signed_in, tmp_path):
    import sqlite3

    challenge = signed_in.post("/api/oxygen-challenges", json={"start_time": "2026-07-02T00:10:00Z"}).json()
    with sqlite3.connect(tmp_path / "owlet.sqlite3") as db:  # a row written before this fix
        db.execute(
            "UPDATE oxygen_challenges SET start_time = ?, end_time = ? WHERE id = ?",
            ("2026-07-02T00:10:00", "2026-07-02T00:30:00", challenge["id"]),
        )
    assert {path: signed_in.get(path).status_code for path in DASHBOARD_APIS} == dict.fromkeys(DASHBOARD_APIS, 200)


@pytest.mark.asyncio
async def test_a_year_typed_with_two_digits_is_rejected(signed_in):
    for start in ("0026-07-02T00:10:00Z", "0001-01-01T00:00:00+14:00", "9999-12-31T23:00:00-14:00"):
        assert signed_in.post("/api/oxygen-challenges", json={"start_time": start}).status_code == 400
    good = signed_in.post("/api/oxygen-challenges", json={"start_time": "2026-07-02T00:10:00Z"}).json()
    url = f"/api/oxygen-challenges/{good['id']}"
    for field in ("start_time", "end_time"):
        assert signed_in.patch(url, json={field: "0026-07-02T00:20:00Z"}).status_code == 400
    assert signed_in.get(url).json()["start_time"] == good["start_time"]


@pytest.mark.asyncio
async def test_a_challenge_already_stored_with_a_two_digit_year_can_be_seen_and_deleted(signed_in, tmp_path):
    with sqlite3.connect(tmp_path / "owlet.sqlite3") as db:
        db.execute(
            "INSERT INTO oxygen_challenges (account_id, start_time, label, notes) VALUES (1, ?, 'x', '')",
            ("0026-07-02T00:10:00+00:00",),
        )
    for path in DASHBOARD_APIS:
        assert signed_in.get(path).status_code == 200
    listed = signed_in.get("/api/oxygen-challenges").json()["items"]
    assert len(listed) == 1
    assert signed_in.delete(f"/api/oxygen-challenges/{listed[0]['id']}").status_code == 200
    assert signed_in.get("/api/summary?hours=24").status_code == 200


@pytest.mark.asyncio
async def test_odd_account_ids_and_extreme_moments_are_not_server_errors(signed_in):
    body = {"start_time": "2026-07-02T00:10:00Z", "account_id": "²"}  # str.isdigit() accepts a superscript 2
    assert signed_in.post("/api/oxygen-challenges", json=body).status_code < 500
    event = {"kind": "Feeding", "at": "2026-07-02T00:10:00Z", "account_id": "²"}
    assert signed_in.post("/api/events", json=event).status_code < 500
    # Valid ISO text, but a moment UTC cannot hold.
    edge = {"kind": "Feeding", "at": "0001-01-01T12:00:00+14:00"}
    assert signed_in.post("/api/events", json=edge).status_code == 400
    for around in ("0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z"):
        assert signed_in.get("/api/readings/window", params={"around": around}).status_code == 400
