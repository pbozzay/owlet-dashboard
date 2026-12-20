import csv
import io

import pytest
from fastapi.testclient import TestClient

from app.auth_store import AuthStore
from app.main import EXPORT_COLUMNS, create_app
from app.models import normalize_reading
from app.store import ReadingStore
from tests.conftest import make_user
from tests.conftest import test_settings as make_settings

URL = "/api/export/readings.csv"


async def _seed(store, account_id, serial, minutes, **extra):
    for minute in minutes:
        await store.insert_reading(
            normalize_reading(
                {"heart_rate": 120 + minute, "oxygen_saturation": 97, "battery": 80, "sleep_state": 8,
                 "last_updated": f"2026-07-02T01:{minute:02d}:00Z", **extra},
                serial,
            ),
            account_id=account_id,
        )


@pytest.fixture
async def bundle(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    await store.init()
    user, session = await make_user(auth, "parent@example.test")
    account = await store.create_account(email="sock@example.test", user_id=user["id"])
    app = create_app(store=store, settings=make_settings(), start_poller=False, auth_store=auth)
    client = TestClient(app)
    client.cookies.set("owlet_session", session)
    return {"app": app, "store": store, "auth": auth, "client": client, "account": account}


def _rows(response):
    return list(csv.DictReader(io.StringIO(response.text)))


@pytest.mark.asyncio
async def test_export_needs_a_session_and_has_no_share_link_twin(bundle):
    anonymous = TestClient(bundle["app"])
    assert anonymous.get(URL, follow_redirects=False).status_code == 401
    paths = {getattr(route, "path", "") for route in bundle["app"].routes}
    assert "/api/export/readings.csv" in paths
    assert not any(path.startswith("/share/") and "export" in path for path in paths)
    token = "test-share-token-123456"
    shared = create_app(
        store=bundle["store"],
        settings=make_settings(owlet_share_token=token),
        start_poller=False,
        auth_store=bundle["auth"],
    )
    assert TestClient(shared).get(f"/share/{token}/api/export/readings.csv").status_code == 404


@pytest.mark.asyncio
async def test_export_matches_the_readings_api_oldest_first(bundle):
    await _seed(bundle["store"], bundle["account"]["id"], "SOCK1", [3, 1, 2])
    response = bundle["client"].get(URL)
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"].startswith('attachment; filename="owlet-readings-')
    assert response.headers["cache-control"] == "no-store"
    assert response.text.splitlines()[0] == ",".join(EXPORT_COLUMNS)

    api = bundle["client"].get("/api/readings").json()
    exported = _rows(response)
    assert [row["recorded_at"] for row in exported] == [row["recorded_at"] for row in api]
    assert exported[0] == {
        "recorded_at": "2026-07-02T01:01:00Z",
        "device_serial": "SOCK1",
        "heart_rate": "121",
        "oxygen_saturation": "97",
        "movement": "",
        "sleep_state": "8",
        "battery": "80",
        "skin_temperature": "",
    }


@pytest.mark.asyncio
async def test_export_zeroes_no_signal_readings_like_the_dashboard(bundle):
    await _seed(bundle["store"], bundle["account"]["id"], "SOCK1", [1])
    await _seed(bundle["store"], bundle["account"]["id"], "SOCK1", [2], sock_off=True)
    exported = _rows(bundle["client"].get(URL))
    api = bundle["client"].get("/api/readings").json()
    assert [row["heart_rate"] for row in exported] == ["121", "0"]
    assert [str(int(row["heart_rate"])) for row in api] == ["121", "0"]


@pytest.mark.asyncio
async def test_export_ranges_and_device_filter(bundle):
    account_id = bundle["account"]["id"]
    await _seed(bundle["store"], account_id, "SOCK1", range(0, 50, 10))   # 01:00 .. 01:40
    await _seed(bundle["store"], account_id, "SOCK2", [5])
    client = bundle["client"]

    def minutes(query):
        return [row["recorded_at"][14:16] for row in _rows(client.get(URL + query))]

    assert minutes("") == ["00", "05", "10", "20", "30", "40"]
    assert minutes("?device=SOCK2") == ["05"]
    # start is inclusive, end exclusive; a value without an offset is UTC.
    assert minutes("?start=2026-07-02T01:10:00Z&end=2026-07-02T01:30:00") == ["10", "20"]
    assert minutes("?start=2026-07-01T19:20:00-06:00") == ["20", "30", "40"]
    # hours counts back from the newest reading, as /api/readings does.
    await _seed(bundle["store"], account_id, "SOCK1", [59])
    await bundle["store"].insert_reading(
        normalize_reading({"heart_rate": 120, "oxygen_saturation": 97, "last_updated": "2026-07-01T23:00:00Z"}, "SOCK1"),
        account_id=account_id,
    )
    assert len(minutes("")) == 8
    assert len(minutes("?hours=1")) == 7

    assert client.get(URL + "?start=yesterday").status_code == 400
    assert client.get(URL + "?hours=1&start=2026-07-02T01:10:00Z").status_code == 400


@pytest.mark.asyncio
async def test_export_only_contains_the_signed_in_users_accounts(bundle):
    store, auth = bundle["store"], bundle["auth"]
    await _seed(store, bundle["account"]["id"], "SOCK1", [1])
    other, _session = await make_user(auth, "other@example.test")
    other_account = await store.create_account(email="other-sock@example.test", user_id=other["id"])
    await _seed(store, other_account["id"], "OTHER", [2])

    assert [row["device_serial"] for row in _rows(bundle["client"].get(URL))] == ["SOCK1"]
    assert bundle["client"].get(f"{URL}?account={other_account['id']}").status_code == 404


@pytest.mark.asyncio
async def test_export_with_no_readings_is_just_the_header(bundle):
    response = bundle["client"].get(URL)
    assert response.status_code == 200
    assert response.text == ",".join(EXPORT_COLUMNS) + "\n"


@pytest.mark.asyncio
async def test_batches_cover_every_reading_once_even_with_equal_timestamps(bundle):
    store, account_id = bundle["store"], bundle["account"]["id"]
    # Two socks reporting at the same instants: a page boundary falls between
    # rows that share a timestamp, which a timestamp-only cursor would skip.
    await _seed(store, account_id, "SOCK1", range(7))
    await _seed(store, account_id, "SOCK2", range(7))
    for batch_size in (1, 2, 3, 5, 14, 15):
        seen = []
        async for batch in store.iter_analysis_readings(account_ids=[account_id], batch_size=batch_size):
            assert 0 < len(batch) <= batch_size
            seen.extend((reading.recorded_at.isoformat(), reading.device_serial) for reading in batch)
        assert len(seen) == 14 and len(set(seen)) == 14, batch_size
        assert [moment for moment, _serial in seen] == sorted(moment for moment, _serial in seen)

    # A second account of the same user, interleaved in time with the first.
    second = await store.create_account(email="second@example.test", user_id=bundle["account"]["user_id"])
    await _seed(store, second["id"], "SOCK3", range(0, 10, 2))
    everything = [account_id, second["id"]]
    for batch_size in (1, 4, 19, 50):
        seen = []
        async for batch in store.iter_analysis_readings(account_ids=everything, batch_size=batch_size):
            seen.extend((reading.recorded_at.isoformat(), reading.device_serial) for reading in batch)
        assert len(seen) == 19 and len(set(seen)) == 19, batch_size
        assert [moment for moment, _serial in seen] == sorted(moment for moment, _serial in seen)
    only_sock3 = [
        reading.device_serial
        async for batch in store.iter_analysis_readings(account_ids=everything, device_serial="SOCK3", batch_size=2)
        for reading in batch
    ]
    assert only_sock3 == ["SOCK3"] * 5

    empty = [batch async for batch in store.iter_analysis_readings(account_ids=[])]
    assert empty == []


@pytest.mark.asyncio
async def test_export_quotes_spreadsheet_formula_like_serials(bundle):
    await _seed(bundle["store"], bundle["account"]["id"], "=1+1", [1])
    await _seed(bundle["store"], bundle["account"]["id"], "SOCK1", [2])
    rows = _rows(bundle["client"].get(URL))
    assert rows[0]["device_serial"] == "'=1+1"
    assert rows[1]["device_serial"] == "SOCK1"


@pytest.mark.asyncio
async def test_a_bound_that_does_not_exist_in_utc_is_rejected(bundle):
    for params in ({"start": "0001-01-01T00:00:00+14:00"}, {"end": "9999-12-31T23:59:59-14:00"}):
        assert bundle["client"].get(URL, params=params).status_code == 400
