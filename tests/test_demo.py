from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.demo import DEMO_ORIGIN, DESKTOP_ORIGIN, DEVICE, DesktopSampleHost, create_sample_app
from app.main import create_app

LOCAL = ("127.0.0.1", 40741)


def test_sample_uses_real_readers_but_does_not_accept_live_credentials(tmp_path: Path):
    sample = create_sample_app(tmp_path / "sample.sqlite", ticking=False)
    with TestClient(sample, base_url=DEMO_ORIGIN, client=LOCAL) as client:
        for page in ("/", "/night", "/rhythms", "/data", "/desktop/mini/player"):
            html = client.get(page)
            assert html.status_code == 200
            assert "SAMPLE DATA" in html.text
            assert "__OWLET_SAMPLE_DATA__=true" in html.text
        assert client.get("/api/health").json()["has_credentials"] is False
        assert client.get("/api/me", cookies={"owlet_session": "unrelated"}).json()["email"] == "sample@owlet.invalid"
        account = client.get("/api/accounts").json()["accounts"][0]
        assert account["display_name"] == "Sample sock"
        assert client.get("/api/devices").json()["devices"][0]["serial"] == DEVICE
        history = client.get("/api/readings", params={"hours": 48, "limit": 1000, "include_raw": "true"}).json()
        assert len(history) >= 1000
        assert any(row["raw"].get("sample_data") for row in history)
        assert client.get("/api/mini").json()["reading"]["reporting"]
        assert client.post("/api/accounts", json={"email": "real", "password": "fake"}).status_code == 404
        assert client.post("/onboarding/link", data={"email": "real", "password": "fake"}).status_code == 404
        assert client.post("/desktop/connect", json={"url": "https://example.invalid"}).status_code == 404
        assert client.post("/sample/scenario", data={"name": "drop"}).status_code == 404
        assert client.post("/sample/scenario", data={"name": "drop"}, headers={"Origin": "http://elsewhere.invalid"}).status_code == 404
        assert client.get("/api/accounts", headers={"host": "other.invalid"}).status_code == 403


def test_rhythms_sample_has_two_weeks_of_meaningful_rollups(tmp_path: Path):
    instance = create_sample_app(tmp_path / "rhythms.sqlite", ticking=False)
    with TestClient(instance, base_url=DEMO_ORIGIN, client=LOCAL) as client:
        for bucket, minimum in (("5m", 3900), ("30m", 640)):
            response = client.get("/api/rollups", params={"bucket": bucket, "hours": 336})
            assert response.status_code == 200
            rows = response.json()["rollups"]
            assert len(rows) >= minimum
            assert sum(row["awake_seconds"] for row in rows) > 5 * 86400
            assert sum(row["light_sleep_seconds"] for row in rows) > 3 * 86400
            assert sum(row["deep_sleep_seconds"] for row in rows) > 86400
            assert min(row["min_oxygen_saturation"] for row in rows
                       if row["min_oxygen_saturation"] is not None) < 90
        feed_events = client.get("/api/events", params={"hours": 336}).json()["events"]
        assert len([event for event in feed_events if event["kind"] == "Feeding"]) >= 50


def test_sample_scenarios_follow_real_normalizer_and_store(tmp_path: Path):
    def scenario(client, name):
        return client.post("/sample/scenario", data={"name": name},
                           headers={"Origin": DEMO_ORIGIN}, follow_redirects=False)

    with TestClient(create_sample_app(tmp_path / "sample.sqlite", ticking=False),
                    base_url=DEMO_ORIGIN, client=LOCAL) as client:
        assert scenario(client, "drop").status_code == 303
        mini = client.get("/api/mini").json()
        assert mini["reading"]["oxygen"] == 87.5
        assert "oxygen" in mini["latest_notification"]["title"].lower()
        assert scenario(client, "disconnect").status_code == 303
        assert client.get("/api/mini").json()["reading"]["reporting"] is False
        assert scenario(client, "low-battery").status_code == 303
        assert client.get("/api/mini").json()["reading"]["battery"] == 8
        assert scenario(client, "normal").status_code == 303
        assert client.get("/api/mini").json()["reading"]["reporting"] is True
        assert scenario(client, "invalid").status_code == 400


def test_launcher_is_opt_in_and_origin_checked(tmp_path: Path, monkeypatch):
    host = DesktopSampleHost()
    opened = []

    async def fake_open():
        opened.append(1)
        return DEMO_ORIGIN + "/"
    monkeypatch.setattr(host, "open", fake_open)
    settings = Settings(_env_file=None, database_path=tmp_path / "live.sqlite", desktop_mode=True)
    for configured in (False, True):
        instance = create_app(settings=settings, start_poller=False,
                              desktop_sample=host if configured else None)
        with TestClient(instance, base_url=DESKTOP_ORIGIN, client=LOCAL) as client:
            assert ("Try with sample data" in client.get("/desktop").text) is configured
            assert client.post("/desktop/sample").status_code == (403 if configured else 404)
            result = client.post("/desktop/sample", headers={"Origin": DESKTOP_ORIGIN},
                                 follow_redirects=False)
            assert result.status_code == (303 if configured else 404)
            if configured:
                assert result.headers["Location"] == DEMO_ORIGIN + "/"
    assert opened == [1]


def test_demo_refuses_existing_database_path(tmp_path: Path):
    target = tmp_path / "existing.sqlite"
    target.write_bytes(b"unchanged")
    with pytest.raises(ValueError, match="fresh database"):
        create_sample_app(target)
    assert target.read_bytes() == b"unchanged"


def test_desktop_sample_keeps_push_disabled_even_with_live_push_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_PUSH_ENABLED", "true")
    monkeypatch.setenv("WEB_PUSH_CONTACT", "mailto:review@example.com")
    key_path = tmp_path / "live-vapid.pem"
    monkeypatch.setenv("WEB_PUSH_VAPID_KEY_FILE", str(key_path))
    sample = create_sample_app(tmp_path / "sample.sqlite", ticking=False)

    with TestClient(sample, base_url=DEMO_ORIGIN, client=LOCAL) as client:
        assert not sample.state.push.available
        response = client.post("/sample/scenario", data={"name": "low-battery"},
                               headers={"Origin": DEMO_ORIGIN}, follow_redirects=False)
        assert response.status_code == 303
        assert client.get("/api/mini").json()["reading"]["battery"] == 8
        assert not key_path.exists()
