from datetime import date, timedelta

import pytest

from app.auth_store import AuthStore
from app.config import Settings
from app.main import _public_account, create_app
from app.owlet_profiles import (
    effective_preferences,
    normalize_profiles,
    save_profiles,
    sync_profiles,
)
from app.store import ReadingStore
from tests.conftest import client_for, make_user

BIRTH = (date.today() - timedelta(days=100)).isoformat()
P1 = {
    "id": "accounts/a/profiles/one",
    "baby_name": "Baby One",
    "birth_date": BIRTH,
    "baby_pronouns": "he",
}
P2 = {"id": "accounts/a/profiles/two", "baby_name": "Baby Two", "baby_pronouns": "she"}


def test_normalization_keeps_only_supported_fields_and_valid_account_profiles():
    result = normalize_profiles(
        {
            "profiles": [
                {
                    "name": P1["id"],
                    "givenName": " Baby One ",
                    "birthdate": BIRTH,
                    "gender": "MALE",
                    "weight": 9,
                    "secret": "hidden",
                },
                {"name": "accounts/another/profiles/one", "givenName": "Wrong account"},
                {"name": "accounts/a/profiles/../oops"},
                {"name": P2["id"], "birthdate": "3000-01-01", "gender": "unknown"},
            ]
        },
        "a",
    )
    assert result == [P1, {"id": P2["id"]}]


def test_existing_manual_values_including_clears_override_imports():
    prefs = {
        "owlet_profiles": [P1],
        "owlet_profile_id": P1["id"],
        "baby_name": "",
        "birth_date": None,
        "baby_pronouns": "they",
    }
    resolved = effective_preferences(prefs)
    assert (resolved["baby_name"], resolved["birth_date"], resolved["baby_pronouns"]) == (
        "",
        None,
        "they",
    )
    assert _public_account({"dashboard_preferences": prefs})["baby_overrides"] == [
        "baby_name",
        "birth_date",
        "baby_pronouns",
    ]


@pytest.mark.asyncio
async def test_singleton_autoselect_multi_requires_choice_and_saved_choice_survives(tmp_path):
    store = ReadingStore(tmp_path / "test.sqlite3")
    await store.init()
    account = await store.create_account(email="synthetic@example.test")
    aid = account["id"]
    multiple = await save_profiles(store, aid, [P1, P2])
    assert multiple["dashboard_preferences"].get("owlet_profile_id") is None
    assert "baby_name" not in effective_preferences(multiple["dashboard_preferences"])
    single = await save_profiles(store, aid, [P1])
    assert effective_preferences(single["dashboard_preferences"])["baby_name"] == "Baby One"
    again = await save_profiles(store, aid, [P2, P1])
    assert again["dashboard_preferences"]["owlet_profile_id"] == P1["id"]
    removed = await save_profiles(store, aid, [])
    assert removed["dashboard_preferences"].get("owlet_profile_id") is None


@pytest.mark.asyncio
async def test_failed_optional_sync_preserves_existing_settings(tmp_path):
    store = ReadingStore(tmp_path / "test.sqlite3")
    await store.init()
    account = await store.create_account(email="synthetic@example.test")
    await save_profiles(store, account["id"], [P1])

    class BrokenClient:
        async def profiles(self):
            raise ValueError("sensitive upstream detail")

    await sync_profiles(store, account["id"], BrokenClient())
    assert (await store.get_account(account["id"]))["dashboard_preferences"]["owlet_profiles"] == [
        P1
    ]


@pytest.mark.asyncio
async def test_refresh_selection_override_reset_and_tenant_isolation(tmp_path, monkeypatch):
    import app.main as main_module

    calls = []

    async def fake_fetch(region, token, *, device_serial=None):
        calls.append(region)
        return [P1, P2]

    monkeypatch.setattr(main_module, "fetch_profiles", fake_fetch)
    store = ReadingStore(tmp_path / "test.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    own = await store.create_account(email="sock@example.test", user_id=user["id"])
    other_user, _ = await make_user(auth, "other@example.test")
    other = await store.create_account(email="other-sock@example.test", user_id=other_user["id"])
    app = create_app(
        store=store, auth_store=auth, settings=Settings(_env_file=None), start_poller=False
    )
    base = f"/api/accounts/{own['id']}"
    with client_for(app, session) as client:
        assert client.post(f"/api/accounts/{other['id']}/profiles/refresh").status_code == 404
        assert calls == []
        assert client.post(base + "/profiles/refresh").status_code == 200
        assert (
            client.patch(base, json={"owlet_profile_id": "accounts/other/profiles/id"}).status_code
            == 400
        )
        assert client.patch(base, json={"owlet_profile_id": []}).status_code == 400
        chosen = client.patch(base, json={"owlet_profile_id": P1["id"]}).json()["account"]
        assert chosen["dashboard_preferences"]["baby_name"] == "Baby One"
        manual = client.patch(
            base, json={"dashboard_preferences": {"baby_name": "My name", "baby_pronouns": "they"}}
        ).json()["account"]
        assert manual["dashboard_preferences"]["baby_name"] == "My name"
        refreshed = client.post(base + "/profiles/refresh").json()["account"]
        assert refreshed["dashboard_preferences"]["baby_name"] == "My name"
        reset = client.patch(base, json={"use_owlet_baby_details": True}).json()["account"]
        assert reset["baby_overrides"] == []
        assert reset["dashboard_preferences"]["baby_name"] == "Baby One"
        assert reset["dashboard_preferences"]["baby_pronouns"] == "he"
        assert (
            client.get("/api/accounts").json()["accounts"][0]["dashboard_preferences"]["birth_date"]
            == BIRTH
        )


@pytest.mark.asyncio
async def test_backfill_toggle_is_persistent_and_owner_scoped(tmp_path):
    store = ReadingStore(tmp_path / "test.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    own = await store.create_account(email="own@example.test", user_id=user["id"])
    other_user, _ = await make_user(auth, "other@example.test")
    other = await store.create_account(email="other-sock@example.test", user_id=other_user["id"])
    app = create_app(
        store=store,
        auth_store=auth,
        settings=Settings(_env_file=None, HISTORY_BACKFILL=False),
        start_poller=False,
    )
    with client_for(app, session) as client:
        assert client.get("/api/history-settings").json()["enabled"] is False
        assert (
            client.patch(
                f"/api/accounts/{other['id']}",
                json={"dashboard_preferences": {"history_backfill_enabled": False}},
            ).status_code
            == 404
        )
        for enabled in [False, True]:
            response = client.patch(
                f"/api/accounts/{own['id']}",
                json={"dashboard_preferences": {"history_backfill_enabled": enabled}},
            )
            assert response.status_code == 200
            assert (
                response.json()["account"]["dashboard_preferences"]["history_backfill_enabled"]
                is enabled
            )
            assert (await store.get_account(own["id"]))["dashboard_preferences"][
                "history_backfill_enabled"
            ] is enabled
        client.patch(
            f"/api/accounts/{own['id']}",
            json={"dashboard_preferences": {"history_backfill_enabled": "false"}},
        )
        assert (await store.get_account(own["id"]))["dashboard_preferences"][
            "history_backfill_enabled"
        ] is True


def service(dsn="DSN1", *names):
    return {"device": {"dsn": dsn}, "profiles": list(names or (P1["id"],))}


@pytest.mark.parametrize("payload", [
    {},
    {"services": []},
    {"services": [service("OTHER")]},
    {"services": [service(), service()]},
    {"services": [{"device": {"dsn": "DSN1"}, "profiles": []}]},
    {"services": [service("DSN1", P1["id"], P2["id"])]},
    {"services": [service("DSN1", "accounts/other/profiles/one")]},
    {"services": [service("DSN1", "accounts/a/profiles/%2e%2e")]},
    {"services": [service("DSN1", "accounts/a/profiles/")]},
    {"services": [service("DSN1", {"name": P1["id"]})]},
])
def test_services_does_not_guess_an_association(payload):
    from app.owlet_profiles import services_profile_payload

    with pytest.raises(ValueError):
        services_profile_payload(payload, "a", "DSN1")


class ProfileHTTPStub:
    """Stand in for aiohttp with synthetic auth and HTTP replies; no network traffic."""

    def __init__(self, status=500, services=None):
        self.status = status
        self.services = services if services is not None else {
            "services": [service("OTHER", P2["id"]), service()]
        }
        self.calls = []

    class Response:
        def __init__(self, status, body):
            self.status, self.body = status, body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def raise_for_status(self):
            if self.status >= 400:
                raise RuntimeError("Synthetic HTTP error")

        async def json(self):
            return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.Response(200, {"user_id": "a", "id_token": "synthetic-token"})

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url.endswith("/profiles"):
            return self.Response(self.status, {"profiles": [{"name": P1["id"], "givenName": "Baby One"}]})
        assert url == "https://accounts.eu.owletdata.com/v2/accounts/a/services"
        return self.Response(200, self.services)


@pytest.mark.asyncio
@pytest.mark.parametrize("region,status,serial", [
    ("world", 500, "DSN1"), ("europe", 401, "DSN1"),
    ("europe", 404, "DSN1"), ("europe", 503, "DSN1"), ("europe", 500, None),
])
async def test_profile_fallback_is_only_for_eu_500_with_known_serial(monkeypatch, region, status, serial):
    from app import owlet_profiles as op

    stub = ProfileHTTPStub(status)
    monkeypatch.setattr(op.aiohttp, "ClientSession", lambda **kwargs: stub)
    with pytest.raises(RuntimeError):
        await op.fetch_profiles(region, "refresh", device_serial=serial)
    assert len(stub.calls) == 2


@pytest.mark.asyncio
async def test_normal_success_does_not_query_services(monkeypatch):
    from app import owlet_profiles as op

    stub = ProfileHTTPStub(200)
    monkeypatch.setattr(op.aiohttp, "ClientSession", lambda **kwargs: stub)
    assert await op.fetch_profiles("europe", "refresh", device_serial="DSN1") == [
        {"id": P1["id"], "baby_name": "Baby One"}
    ]
    assert len(stub.calls) == 2


@pytest.mark.asyncio
async def test_manual_profile_refresh_fallback_is_account_scoped_and_preserves_settings(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from app import owlet_profiles as op
    from app.models import normalize_reading

    stub = ProfileHTTPStub()
    monkeypatch.setattr(op.aiohttp, "ClientSession", lambda **kwargs: stub)
    store = ReadingStore(tmp_path / "test.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    own = await store.create_account(email="sock@example.test", user_id=user["id"], region="europe", refresh_token="refresh")
    other = await store.create_account(email="other@example.test", user_id=user["id"], region="europe", refresh_token="other")
    # The newer reading from another linked account must not choose its sock.
    for account, serial in [(own, "DSN1"), (other, "OTHER")]:
        await store.insert_reading(
            normalize_reading({"hr": 120, "ox": 98, "data_updated_at": datetime.now(UTC).isoformat()}, serial),
            account_id=account["id"],
        )
    app = create_app(store=store, auth_store=auth, settings=Settings(_env_file=None), start_poller=False)
    url = f"/api/accounts/{own['id']}/profiles/refresh"
    with client_for(app, session) as client:
        response = client.post(url)
        assert response.status_code == 200
        prefs = response.json()["account"]["dashboard_preferences"]
        assert prefs["owlet_profile_id"] == P1["id"]
        assert "baby_name" not in prefs  # identity only
        assert stub.calls[-1][1]["headers"]["Authorization"] == "Bearer synthetic-token"
        assert stub.calls[-1][1]["headers"]["Accept-Language"] == "en-US,en;q=0.9"

        await save_profiles(store, own["id"], [P1])
        assert client.post(url).json()["account"]["dashboard_preferences"]["baby_name"] == "Baby One"
        await save_profiles(store, own["id"], [P2])
        before = (await store.get_account(own["id"]))["dashboard_preferences"]
        assert client.post(url).status_code == 503
        assert (await store.get_account(own["id"]))["dashboard_preferences"] == before
        stub.services = {"services": [service(), service()]}
        assert client.post(url).status_code == 503
        assert (await store.get_account(own["id"]))["dashboard_preferences"] == before


@pytest.mark.asyncio
async def test_service_discovery_keeps_cached_profiles_and_requires_choice(tmp_path):
    from app.owlet_profiles import ServiceProfiles

    store = ReadingStore(tmp_path / "test.sqlite3")
    await store.init()
    account = await store.create_account(email="synthetic@example.test")
    aid = account["id"]
    await save_profiles(store, aid, [P1, P2])
    result = await save_profiles(store, aid, ServiceProfiles([{"id": P1["id"]}]))
    prefs = result["dashboard_preferences"]
    assert prefs["owlet_profiles"] == [P1, P2]
    assert prefs.get("owlet_profile_id") is None
